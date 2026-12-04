# Trove Licensing — Phase 1 (anonymous account + entitlement foundation)

This is **Phase 1** of the commercialization plan in
[`docs/COMMERCIALIZATION_SPEC.md`](../docs/COMMERCIALIZATION_SPEC.md): the
anonymous-account and license/metering foundation that later phases (payments,
UI gating, distribution) plug into.

It is **two independent components**:

| Component | Dir | Runs where | Holds |
|---|---|---|---|
| **App module** | [`trove_license/`](.) | the user's machine (ships with the recorder) | account keypair, recovery phrase, machine fingerprint, **public** license key (verify-only) |
| **License/metering service** | [`../license_service/`](../license_service) | our cloud (dev: local Docker) | authoritative quota counters, the **private** license key (mint-only), zero-PII **PostgreSQL** store |

> **Scope of Phase 1:** account + entitlement + metering plumbing only. **No
> payments** (BTCPay/IPSP come in Phase 3), **no recorder changes**, **no UI
> changes** — the clean Python API below is what the recorder/UI will call in a
> later phase. The app module does **not** edit `webui.py` or `live_backend/`.

---

## Why it is shaped this way (from the spec)

- **Sell the tool, never the content** (§1.1). Our servers only ever touch
  licensing, anonymous account state, usage counters — never media, model
  names, URLs, or recordings.
- **Zero-PII, pseudonymous accounts** (§4). An account is a random keypair; its
  id is an opaque hash of its public key. We can see usage *per handle*, never
  *who* the handle is. There is no email, name, phone, or password anywhere.
- **Server-authoritative metering** (§3, §5). Client counters are trivially
  reset, so the free-tier count lives on the server. The 1-hour cap is enforced
  locally by the recorder *and* backstopped by the server.
- **Asymmetric licensing** (§7). The service signs entitlement tokens with a
  private key; the app embeds only the public key, so it can *verify* but never
  *forge* a license.

---

## Free tier (locked decision, spec §0)

**5 recording sessions per rolling 24-hour window, each capped at 1 hour.**
Paid is a **subscription** (entitlement carries an `expiry`). Those numbers live
in one place each:

- App side: `trove_license.entitlements` (`FREE_SESSION_LIMIT`,
  `FREE_WINDOW_SECONDS`, `MAX_SESSION_SECONDS`, `OFFLINE_GRACE_SECONDS`).
- Server side (authoritative): `license_service.config.Settings`
  (env-overridable: `TROVE_FREE_LIMIT`, `TROVE_FREE_WINDOW`, `TROVE_MAX_SESSION`, …).

---

## The anonymous account

```
recovery phrase (BIP39, 24 words)
        │  phrase_to_entropy()           (checksummed; detects typos)
        ▼
   256-bit entropy  ── sha256("trove-account-ed25519-v1" ‖ entropy) ─▶ Ed25519 private seed
        │                                                                    │
        │                                                             public key
        │                                                                    │
        └──────────────── account_id = sha256("trove-account-id-v1" ‖ pubkey)[:16] (32 hex)
```

- The **recovery phrase is the only root secret.** Everything else is derived
  from it, so the phrase alone rebuilds the whole account. Lose it = lose the
  account; we hold no identity to recover against (by design, §4).
- The phrase is standard **BIP39 English** (the audited 2048-word list ships in
  [`data/bip39_english.txt`](data/bip39_english.txt)), so it is human-readable
  and its checksum catches transcription errors.
- `account_id = H(public_key)` means the account id is **cryptographically bound
  to the keypair** — the service recomputes it from the public key on every
  request, so there is no trust-on-first-use window and no way to present a key
  that is not yours (see auth below).

### Machine fingerprint (§4, §7)

`fingerprint.machine_fingerprint()` returns a stable, salted 128-bit hash of a
few hardware-ish signals (OS, hostname, CPU, primary MAC, Windows volume
serial). We ship only the hash — never the raw ids — and the service stores only
the hash. Paid tokens are bound to it so one license cannot fan out across
machines.

### Where state lives (§4, §9.1)

`state.py` persists to a small file **outside** the recorder's `config.json`
(which is UI-editable and screenshot-prone): `%APPDATA%\Trove\account.json` on
Windows, `~/.config/trove/account.json` elsewhere, or `$TROVE_STATE_DIR`. It is
written atomically with owner-only permissions and holds the root entropy plus
cached entitlement token + quota snapshot.

---

## The clean API for the recorder / UI

```python
from trove_license import Account, EntitlementManager, LicenseClient, RequestsTransport

account = Account.load_or_create()        # first run generates + persists the account
client  = LicenseClient(account, RequestsTransport("https://license.example"))

client.session_start()                    # authoritative check; caches the quota snapshot
allowed, reason, remaining = client.manager.can_start_session()
#   -> (True,  "paid", None)                     paid + unexpired (or offline grace)
#   -> (True,  "free_quota", 3)                  3 free sessions left today
#   -> (False, "free_quota_exhausted", 0)        out of free quota this window
#   -> (True,  "needs_server_confirmation", None) unknown locally -> call session_start()

ent = client.manager.entitlements()       # full picture for the UI (tier, expiry, remaining, …)
```

- `can_start_session()` is a **fast local pre-check** so the UI can grey out a
  button without a round-trip. The **authoritative** gate is the service's
  `POST /session/start` response (which `LicenseClient.session_start()` caches).
- For paid accounts the signed token is authoritative locally, with a 7-day
  **offline-grace** window so the app keeps working without connectivity (§7).

---

## How the app and service talk

Every call is signed with the account key. The scheme is **stateless** — no
shared secret, no trust-on-first-use:

```
request  ──▶  headers:
                X-Trove-Account    = account_id
                X-Trove-PubKey     = base64url(public_key)
                X-Trove-Timestamp  = unix seconds
                X-Trove-Signature  = Ed25519( canonical(method,path,account,pubkey,ts,body) )

service verifies:
  1. account_id == sha256("trove-account-id-v1" ‖ pubkey)[:16]   (identity binding)
  2. |now - ts| <= skew                                           (replay window)
  3. signature valid over the canonical bytes                     (integrity)
```

Spoofing another account's quota would require finding a public key that hashes
to their id — i.e. breaking SHA-256.

### Endpoints (spec §5)

| Method & path | Purpose | Auth | Response highlights |
|---|---|---|---|
| `POST /session/start` | rolling-window quota check; creates a session | signed | `allowed, reason, remaining, limit, window_reset_at, max_session_seconds, session_id` |
| `POST /session/heartbeat` | keep a session alive; 1h-cap backstop | signed | `should_stop, reason, elapsed_seconds, seconds_left` |
| `POST /license/activate` | bind a machine, mint a signed entitlement token | signed | `token, entitlements, reason` |
| `GET  /license/status` | current entitlements as a fresh signed token | signed | `token, entitlements, reason` |
| `GET  /pubkey` | the service's verify-only public key | none (public) | `algorithm, public_key` |

> Phase 1 has no payments, so `POST /license/activate` only succeeds for an
> already-paid account or with a dev voucher (`$TROVE_SERVICE_VOUCHERS`). That
> voucher path is a **placeholder** the BTCPay/IPSP webhooks will replace in
> Phase 3; nothing else about the flow changes.

### Entitlement token (spec §7)

Compact, JWS-like, Ed25519:

```
base64url(canonical_json(payload)) + "." + base64url(signature)
payload = { account_id, tier, expiry, machine_fingerprint, activation_id, issued_at }
```

The service mints it (`license_service.tokens`); the app verifies it
(`trove_license.tokens`, embedding the public key from `TROVE_LICENSE_PUBKEY`,
an explicit arg, or `data/license_service_pub.txt`).

---

## Zero-PII store (spec §5, §9.1)

**PostgreSQL** (SQLAlchemy Core + Alembic migrations), keyed by `account_id`:

- `accounts`: `account_id, public_key, tier, paid_expiry, activation_id,
  machine_fingerprint (hash), created_at, last_seen`.
- `sessions`: `session_id, account_id, started_at, last_heartbeat, ended_at,
  stop_reason` — just timestamps, so the rolling-window count is one
  `COUNT(*) WHERE started_at >= now - window`.

No emails, names, model names, URLs, recordings, or persistent IPs. The
`public_key` is a random point and `machine_fingerprint` is a salted hash;
neither identifies a person.

---

## Running

### The whole stack, locally, one command (no cloud)

```bash
cd license_service
cp .env.example .env           # optional; sensible defaults otherwise
docker compose up --build      # Postgres + FastAPI service, with healthchecks
curl http://127.0.0.1:8900/healthz
curl http://127.0.0.1:8900/pubkey          # bake this key into the app build
```

`docker compose up` brings up Postgres and the service; the service container
runs `alembic upgrade head` on start, then serves with uvicorn. See
[`../license_service/README.md`](../license_service/README.md) for env knobs.

### The service without Docker

```bash
pip install -r license_service/requirements.txt
export TROVE_DATABASE_URL="postgresql+psycopg://trove:trove@localhost:5432/trove"
(cd license_service && alembic upgrade head)
uvicorn --factory license_service.app:create_app --host 127.0.0.1 --port 8900
```

### Tests (run against a REAL Postgres — no mocks)

```bash
pip install -r license_service/requirements-dev.txt
# Point at any Postgres (e.g. the compose db: `docker compose up -d db`):
export TROVE_TEST_DATABASE_URL="postgresql+psycopg://trove:trove@localhost:5432/trove"
pytest tests/trove/ -q
```

The DB-backed tests create the schema via the **real Alembic migrations**, then
run each test against truncated tables. If `TROVE_TEST_DATABASE_URL` is unset and
Docker is available, the suite spins up Postgres via `testcontainers`; if no
Postgres can be reached, the DB tests `skip` (the pure-crypto tests still run).

Coverage: BIP39 phrase round-trip + checksum, deterministic account derivation,
signed-request auth (incl. tamper/replay/spoof), token sign/verify (incl.
expiry/binding), the rolling-window quota against Postgres (fill → block → roll
over), the 1-hour cap backstop, the entitlement API (paid / free / exhausted /
offline grace), a **cross-compat** check that the app's and service's duplicated
wire primitives agree byte-for-byte, and a **full end-to-end test**
(`test_e2e_postgres.py`): account → signed request → Postgres metering → signed
token → app verifies with the embedded public key.

---

## Security notes (spec §7, §9)

- Signatures stop **forgery**, not local **binary patching**. A determined user
  can patch a local boolean; that is why the free-tier's real enforcement is the
  **server-side counter**, and paid value should lean on things that need the
  server. The token asymmetry only guarantees a local check cannot *manufacture*
  a server-blessed entitlement.
- TLS, a hardened reverse proxy, and strict rate-limiting are deployment
  concerns for the service (§9.1) and are out of scope for this module.
- The service private key must live in a secret store in production
  (`TROVE_SERVICE_PRIVKEY` / `TROVE_SERVICE_KEY_FILE`), not on disk in the repo.
