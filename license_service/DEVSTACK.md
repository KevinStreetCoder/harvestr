# Local dev stack — real Postgres, no Docker, no admin

Two ways to run the license service against a **real PostgreSQL** locally:

1. **docker compose** (if you have Docker) — see [README.md](README.md).
2. **`devstack.py`** (no Docker, no admin) — downloads the deps as a local
   wheelhouse and a **portable PostgreSQL** (Zonky embedded-postgres binaries),
   initializes a disposable cluster, and runs migrations/tests/service against
   it. This is what to use on a box without Docker (e.g. the current Windows host).

## Quick start

```bash
# one-time: download + install deps, fetch portable Postgres, init cluster, migrate
python license_service/scripts/devstack.py setup

# run the service (foreground) on http://127.0.0.1:8900
# serves the API + the website (/ , /account, /upgrade) + the admin console (/admin).
# a stable dev admin token is auto-created at <dest>/admin_token.txt and printed
# on startup (override with $TROVE_ADMIN_TOKEN); you need it to sign in at /admin.
python license_service/scripts/devstack.py serve

# run the full test suite against the local Postgres
python license_service/scripts/devstack.py test

# lifecycle
python license_service/scripts/devstack.py start|stop|status|url
```

## Where things live

Everything goes in one **durable, disposable** directory (nothing in the repo):

- default `%LOCALAPPDATA%\trove-devstack` (Windows) or `~/.trove-devstack`,
- override with `--dest <dir>` or `$TROVE_DEVSTACK`.

```
<dest>/
  pgsql/        portable Postgres binaries (+ copied MSVC runtime DLLs)
  pgdata/       the cluster (trust auth, user 'trove', db 'trove', port 54329)
  wheelhouse/   downloaded wheels (offline re-install: pip install --no-index --find-links ...)
  service_ed25519.key   stable signing key for `serve`
  pg.log        Postgres log
```

Delete `<dest>` to reset completely. Change the port with `$TROVE_DEVSTACK_PORT`.

## Notes / gotchas

- **Windows-amd64 only** for the portable binaries. On macOS/Linux, install
  Postgres yourself and point `TROVE_DATABASE_URL` / `TROVE_TEST_DATABASE_URL` at it.
- The Zonky binaries need the **MSVC runtime** (`vcruntime140*.dll`, `msvcp140.dll`);
  `setup` copies them from your Python install automatically. Without them `initdb`
  fails with `0xC0000135` (DLL not found).
- The minimal binaries ship **no `psql`/`createdb`**; `setup` creates the database
  via `psycopg` instead.
- `setup --jar <path>` reuses an already-downloaded Zonky jar instead of fetching it.
- This stack is for **development/testing only** — trust auth, a throwaway key,
  and a local-only listener. Production uses the compose stack / a managed Postgres.
