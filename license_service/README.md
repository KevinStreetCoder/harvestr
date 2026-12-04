# Trove License/Metering Service

The cloud half of Trove Phase 1: a FastAPI app that is the **authoritative**
source for free-tier metering and the **only** party that can mint signed
entitlement tokens. It stores **zero identifying data** in **PostgreSQL**.

Full architecture, endpoint reference, token format, and the signed-request
scheme are documented once, next to the app module, in
[`../trove_license/README.md`](../trove_license/README.md).

## Stack

- **FastAPI** + uvicorn, structured JSON logging, `/healthz` liveness.
- **PostgreSQL** via **SQLAlchemy Core**, schema managed by **Alembic**.
- **docker-compose** brings the whole thing up locally with one command.
- Everything runs **locally, no cloud dependency**, to develop or test.

## One command, fully local

```bash
cp .env.example .env            # optional; defaults work out of the box
docker compose up --build       # Postgres + service, with healthchecks
```

- `db` (postgres:16-alpine) comes up first; the `service` waits for its
  healthcheck, runs `alembic upgrade head`, then serves on `:8900`.
- `GET /healthz` → `{"status":"ok","db":"ok"}` once ready.
- `GET /pubkey` → the verify-only public key to embed in the app build.

Generate a stable signing key for `.env` (otherwise an ephemeral one is made on
each boot):

```bash
python -c "from license_service import _crypto as c; print(c.b64u_encode(c.gen_private_seed()))"
```

## Without Docker

No Docker and no admin? Use the portable-Postgres dev stack (downloads deps as a
local wheelhouse + a portable PostgreSQL, inits a disposable cluster, migrates):

```bash
python scripts/devstack.py setup     # one-time: deps + portable Postgres + migrate
python scripts/devstack.py serve     # http://127.0.0.1:8900
python scripts/devstack.py test      # full suite against the local Postgres
```

See [DEVSTACK.md](DEVSTACK.md). Or wire it up by hand against any Postgres:

```bash
pip install -r requirements.txt
export TROVE_DATABASE_URL="postgresql+psycopg://trove:trove@localhost:5432/trove"
alembic upgrade head
uvicorn --factory license_service.app:create_app --host 127.0.0.1 --port 8900
```

## Website (account + admin UI)

The service also serves the Trove website on the same port, so `devstack.py serve`
brings up the API **and** both UIs together on `:8900`:

| Path | What |
|---|---|
| `/` | Landing + anonymous onboarding |
| `/account` | Create account (shows the BIP39 phrase once), status, quota meter |
| `/upgrade` | Subscription plans; the crypto-checkout CTA is a Phase-3 **stub** |
| `/admin` | Operator console (stats, account search, subscription + quota management) |

The account pages do **all** key handling in the browser
([`web/static/trove-crypto.js`](web/static/trove-crypto.js), vendored tweetnacl):
the seed never reaches the server, which only ever sees the same Ed25519-signed
requests the desktop app sends. The only new account-facing endpoint is
`GET /account/overview` (signed, read-only) for the status page.

The admin console is gated by `TROVE_ADMIN_TOKEN` (a shared operator secret,
sent as `X-Trove-Admin-Token` or `Authorization: Bearer …`), a **different trust
domain** from account keypairs. It operates only on opaque `account_id`s, tiers,
entitlements and usage, never identities. Admin API:

```
GET  /admin/api/stats                              aggregate metrics
GET  /admin/api/accounts?query=&limit=&offset=     list accounts (by opaque id)
GET  /admin/api/accounts/{id}                      detail: entitlement + usage + recent sessions
POST /admin/api/accounts/{id}/subscription         {action: grant|extend|revoke, days}
POST /admin/api/accounts/{id}/quota                {action: set_limit|clear_limit|reset, limit}
```

`devstack.py serve` sets a stable dev admin token automatically (persisted at
`<devstack>/admin_token.txt`) and prints it on startup; override with
`TROVE_ADMIN_TOKEN`.

## Migrations (Alembic)

The DB URL comes from `$TROVE_DATABASE_URL` / `$DATABASE_URL` (never from
`alembic.ini`), and migrations target the same `license_service.db.metadata` the
app uses, so they cannot drift.

```bash
alembic upgrade head          # apply
alembic revision -m "msg"     # new migration (autogenerate: --autogenerate)
alembic downgrade -1          # roll back one
```

## Tests — real Postgres, no mocks

```bash
pip install -r requirements-dev.txt
export TROVE_TEST_DATABASE_URL="postgresql+psycopg://trove:trove@localhost:5432/trove"
pytest ../tests/trove/ -q
```

Schema is created via the real migrations; each test runs against truncated
tables. `test_e2e_postgres.py` drives the full loop end-to-end
(account → signed request → Postgres metering → signed token → app verifies).
If `TROVE_TEST_DATABASE_URL` is unset and Docker is present, the suite uses
`testcontainers` to start Postgres automatically.

## Env knobs

| Var | Default | Meaning |
|---|---|---|
| `TROVE_DATABASE_URL` / `DATABASE_URL` | *(required)* | SQLAlchemy URL, e.g. `postgresql+psycopg://trove:trove@localhost:5432/trove` |
| `TROVE_SERVICE_PRIVKEY` | *(auto)* | base64url Ed25519 seed; set for a stable key |
| `TROVE_ADMIN_TOKEN` | *(empty)* | admin-console secret; **unset disables** `/admin` + `/admin/api/*` (403) |
| `TROVE_DB_POOL_SIZE` / `TROVE_DB_MAX_OVERFLOW` | `5` / `10` | SQLAlchemy connection pool |
| `TROVE_FREE_LIMIT` | `5` | free sessions per rolling window |
| `TROVE_FREE_WINDOW` | `86400` | rolling window (seconds) |
| `TROVE_MAX_SESSION` | `3600` | per-session 1-hour cap (seconds) |
| `TROVE_PAID_TERM` | `2592000` | paid subscription term per activation (seconds) |
| `TROVE_TOKEN_TTL` | `1209600` | status-token lifetime (seconds) |
| `TROVE_MAX_SKEW` | `300` | allowed request timestamp skew (seconds) |
| `TROVE_LOG_JSON` / `TROVE_LOG_LEVEL` | `1` / `INFO` | structured logging |
| `TROVE_SERVICE_VOUCHERS` | *(empty)* | Phase-1 dev vouchers; **placeholder** for the Phase-3 BTCPay/IPSP webhooks |

> **Phase 1 has no payments.** `POST /license/activate` only succeeds for an
> already-paid account or with a configured dev voucher. Do not set vouchers in
> production — they exist so the activate → mint → verify path is testable
> before the payment webhooks land.

## Zero-PII

The store holds an opaque `account_id`, the random `public_key`, tier /
entitlement fields, a salted `machine_fingerprint` hash, and session
*timestamps*. No emails, names, model names, URLs, recordings, or persistent
IPs. Request logs record method/path/status/timing only — never bodies, keys,
tokens, fingerprints, or client IPs.
