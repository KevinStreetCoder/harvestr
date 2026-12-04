# Trove License/Metering Service

The cloud half of Trove Phase 1: a tiny FastAPI app that is the **authoritative**
source for free-tier metering and the **only** party that can mint signed
entitlement tokens. It stores **zero identifying data**.

Full architecture, endpoint reference, token format, and the signed-request
scheme are documented once, next to the app module, in
[`../trove_license/README.md`](../trove_license/README.md).

## Quick start

```bash
pip install -r requirements.txt
uvicorn --factory license_service.app:create_app --host 127.0.0.1 --port 8900
```

On first run the service generates its Ed25519 signing key and a SQLite DB under
`./.license_service/` (override via `TROVE_SERVICE_DATA_DIR`, `TROVE_SERVICE_DB`,
`TROVE_SERVICE_KEY_FILE`, or supply the key directly with `TROVE_SERVICE_PRIVKEY`).
`GET /pubkey` returns the verify-only public key to embed in the app build.

## Env knobs

| Var | Default | Meaning |
|---|---|---|
| `TROVE_FREE_LIMIT` | `5` | free sessions per rolling window |
| `TROVE_FREE_WINDOW` | `86400` | rolling window (seconds) |
| `TROVE_MAX_SESSION` | `3600` | per-session 1-hour cap (seconds) |
| `TROVE_PAID_TERM` | `2592000` | paid subscription term per activation (seconds) |
| `TROVE_TOKEN_TTL` | `1209600` | status-token lifetime (seconds) |
| `TROVE_MAX_SKEW` | `300` | allowed request timestamp skew (seconds) |
| `TROVE_SERVICE_VOUCHERS` | *(empty)* | Phase-1 dev vouchers; **placeholder** for the Phase-3 BTCPay/IPSP webhooks |

> **Phase 1 has no payments.** `POST /license/activate` only succeeds for an
> already-paid account or with a configured dev voucher. Do not expose vouchers
> in production — they exist so the activate → mint → verify path is testable
> before the payment webhooks land.
