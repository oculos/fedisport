# Fedisport

A federated home for your sport activities. Upload what your watch records, see your
year without a subscription, and share with friends anywhere on the fediverse,
while your GPS tracks and .fit files never leave your server.

**Status:** early rewrite (M0). The ingest pipeline, privacy zones, federated workout
format and the web shell are in; the database, login and federation are next.

## Try it

```sh
uv sync
uv run pytest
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

License: CC0 1.0.
