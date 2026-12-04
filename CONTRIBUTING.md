# Contributing

Thanks for wanting to help. Fedisport is young: open an issue before starting anything
big, so we can agree on the shape first.

## Running it

```sh
uv sync
scripts/test.sh            # every test, on a throwaway PostGIS (Docker)
uv run ruff format fedisport tests && uv run ruff check .
```

`scripts/test.sh` starts `compose.test.yaml` and leaves it running for the next run;
stop it with `docker compose -f compose.test.yaml down`. The tests never touch a real
database: they refuse to run against one that isn't the throwaway.

A full instance on your machine: `fedisport new-env --domain localhost > .env`, adjust
the URLs to `http://localhost:8000` and `http://localhost:8080`, then
`docker compose up -d`.

## How we write code

- **Privacy first.** Routes are trimmed before anything is drawn or sent; heart rate
  stays on the server; visibility rules live in one place (`domain/social.py`) and every
  page and federation endpoint uses them. A change that shows data somewhere new needs a
  test that shows who can't see it.
- **Untrusted input stays fenced.** Files are parsed in the process pool with limits
  (`cpu.py`); URLs from outside go only through `federation/fetch.py`.
- **Tests with the change.** Behaviour is tested through the web app where it can be
  (`tests/test_db.py` has the helpers: `make_user`, `login_as`, a pretend remote server).
- **Plain words in the UI.** Short sentences, no jargon, say what happens and why.
- **Migrations** with Alembic in `fedisport/db/migrations/versions/`, with a working
  `downgrade()`.
- Ruff's format and checks must pass; CI also runs `pip-audit`.

## Security issues

Not in public issues: see [SECURITY.md](SECURITY.md).

## Licence

By contributing you agree your contribution is released under this project's licence,
the GNU Affero General Public License, version 3 or later (AGPL-3.0-or-later).
