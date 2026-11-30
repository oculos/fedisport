# Security

Fedisport holds people's locations, health data and private messages, so we take
reports seriously and fix them first.

## Reporting a vulnerability

Please **don't open a public issue**. Report it privately through GitHub instead:
**Security → Report a vulnerability** on this repository. Include what you found, how to
reproduce it, and what an attacker could do with it.

You'll get an answer within a week. We'll agree on a date to publish together once a
fix is out, and credit you unless you'd rather not be named.

## What's in scope

The code in this repository: the web app, federation (ActivityPub, HTTP signatures),
uploads and imports, sign-in and sessions, and the deployment files here. Things that
matter most here:

- anything that reveals a route, a place, heart rate or an activity to someone it
  wasn't shared with, on this server or another;
- getting into someone else's account, or acting as them toward other servers;
- making the server fetch or deliver where it shouldn't (SSRF), or reading files;
- taking an instance down with little effort.

Keycloak, PostgreSQL and the other projects we build on have their own processes;
problems in how Fedisport uses them are in scope.

## Supported versions

Only the latest release gets security fixes while Fedisport is young.

## For instance owners

- Keep up with releases: each one says when it contains security fixes.
- The reverse proxy must do TLS; never expose the Keycloak admin console publicly
  (see the README).
- Keep `FEDISPORT_KEY_ENCRYPTION_KEY` and the backup password outside the server too:
  without them, backups can't be read.
