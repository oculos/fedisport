# Credits

Fedisport is built on other people's free software and open data. Thank you to everyone
who makes these.

## Map data

- **[OpenStreetMap](https://www.openstreetmap.org/copyright)**: map data © OpenStreetMap
  contributors, available under the Open Database License (ODbL). The street maps under
  routes, the shared route pictures and place names all come from it.
- **[Protomaps](https://protomaps.com)**: the OpenStreetMap vector tiles, their map
  style ([basemaps](https://github.com/protomaps/basemaps)), and the
  [PMTiles](https://github.com/protomaps/PMTiles) format and tools (go-pmtiles) that let
  each server host its own map.
- **[Nominatim](https://nominatim.org)**: turns start points into place names.

## In the browser

These files are served by each Fedisport server, so the browser fetches nothing from
anywhere else. Each comes with its own licence file.

- **[htmx](https://htmx.org)** (0BSD): the page updates without full reloads.
- **[MapLibre GL JS](https://maplibre.org)** (BSD-3-Clause): the interactive maps.
- **[Inter](https://rsms.me/inter/)** (SIL Open Font License): the typeface.
- **[Noto Sans](https://fonts.google.com/noto)** (SIL Open Font License): the labels on
  the maps, through Protomaps' basemaps-assets.

## On the server

- **[Python](https://www.python.org)**, with
  [FastAPI](https://fastapi.tiangolo.com), [Starlette](https://www.starlette.io) and
  [Uvicorn](https://www.uvicorn.org) for the web server,
  [Jinja](https://jinja.palletsprojects.com) for the pages and
  [Pydantic](https://docs.pydantic.dev) for settings.
- **[PostgreSQL](https://www.postgresql.org)** and **[PostGIS](https://postgis.net)** to
  store activities and routes, through [SQLAlchemy](https://www.sqlalchemy.org),
  [GeoAlchemy 2](https://geoalchemy-2.readthedocs.io),
  [psycopg](https://www.psycopg.org) and [Alembic](https://alembic.sqlalchemy.org).
- **[Procrastinate](https://procrastinate.readthedocs.io)** for the background queue:
  imports, maps and delivery to the fediverse.
- **[Keycloak](https://www.keycloak.org)** for accounts and sign-in, with
  [Authlib](https://authlib.org) on Fedisport's side.
- **[fitdecode](https://github.com/polyvertex/fitdecode)** and
  **[gpxpy](https://github.com/tkrajina/gpxpy)** to read activity files, with
  [defusedxml](https://github.com/tiran/defusedxml) keeping that safe.
- **[Pillow](https://python-pillow.org)** and
  [pillow-heif](https://github.com/bigcat88/pillow_heif) for photos and route pictures.
- **[cryptography](https://cryptography.io)** for ActivityPub signatures and keys at
  rest, [HTTPX](https://www.python-httpx.org) for talking to other servers,
  [nh3](https://github.com/messense/nh3) for cleaning remote HTML,
  [itsdangerous](https://itsdangerous.palletsprojects.com) for sessions and
  [python-multipart](https://github.com/Kludex/python-multipart) for uploads.

## The fediverse

- **[ActivityPub](https://www.w3.org/TR/activitypub/)**, the W3C standard that lets
  Fedisport talk to Mastodon and every other fediverse server.

## Documentation and website

- This documentation is made with [MkDocs](https://www.mkdocs.org) and
  [Material for MkDocs](https://squidfunk.github.io/mkdocs-material/).
- [joinfedisport.org](https://joinfedisport.org) is made with [Hugo](https://gohugo.io).

## Fedisport's own licence

Fedisport is free software under the
[GNU Affero General Public License, version 3 or later](https://github.com/oculos/fedisport/blob/main/LICENSE).
You may use, change and share it. If you run a changed version for other people, you must
offer them its source code too, under the same licence. Set `FEDISPORT_SOURCE_URL` to
where you publish your changes: every page links to it.

Fedisport comes with no warranty, and its authors accept no liability for its use. See
sections 15 and 16 of the licence.
