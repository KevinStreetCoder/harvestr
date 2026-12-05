# Trove security posture (Phase 4 hardening review)

Scope: the local recorder (`webui.py`, :7860) and the license/metering service
(`license_service/`, :8900). Spec reference: COMMERCIALIZATION_SPEC.md §9.

## Review findings (2026-12-05)

| Area | State | Notes |
|------|-------|-------|
| Network binding | OK | Recorder defaults to `127.0.0.1` (`webui.py --host`, packaged `trove_app.py`); the service runs behind uvicorn `--host 127.0.0.1`. Neither listens on `0.0.0.0` by default. |
| CORS (service) | OK | No CORS middleware is installed, so browsers enforce same-origin on `:8900`; no cross-origin reads of account/admin/pay endpoints. The recorder->service calls are server-side (no browser CORS). |
| Admin surface | OK | `/admin` + `/admin/api/*` require the `x-trove-admin-token` (or `Authorization: Bearer`) and are **not** in the public nav or footer. Unset token disables the whole admin surface (403). |
| Rate limiting | OK | An in-memory IP limiter runs in middleware for every path except `/static` and `/healthz`, so it covers `/pay/*`, `/version` and the webhook. Signed endpoints additionally get a per-account limiter. |
| Secrets in logs | OK | The request log records method/path/status/timing only, never bodies or headers. Webhook bodies and signatures are not logged. Account ids and the recovery phrase are masked everywhere a human can see them (`trove_link.mask_account_id`). |
| Payment webhook | OK | `/pay/btcpay/webhook` verifies an HMAC-SHA256 signature in constant time and **fails closed** (401) on a missing/forged signature. Grants are idempotent (an invoice can never double-grant). |
| Secrets at rest / in VCS | OK | All secrets are env-only (service key file or `TROVE_SERVICE_PRIVKEY`, admin token, BTCPay keys/webhook secret). `.env.example` ships blanks; bundled binaries are git-ignored. No secrets committed. |

## Changes made in Phase 4

- **Optional local-UI auth** (`TROVE_UI_AUTH=1` + `TROVE_UI_PASSPHRASE`): gates
  the `:7860` dashboard behind a local unlock so a stranger on the same machine
  or LAN cannot drive the recorder. Anonymous (on-device passphrase, no third
  party), signed `httponly`/`SameSite=Lax` cookie. **Default OFF**, and it
  **fails open** if the flag is set without a passphrase, so the operator can
  never lock themselves out. API calls return `401 ui_auth_required` while
  locked; documents get a self-contained unlock screen.
- **aria2 download pinning**: `build.ps1` now verifies the aria2 zip against a
  pinned SHA256 (`$ARIA2_SHA256` / `TROVE_ARIA2_SHA256`) when set, making the
  fetch tamper-evident (ffmpeg was already checksum-verified).

## Residual notes / recommendations

- The recorder's local HTTP API is unauthenticated by default (same trust model
  as a local dev server). `TROVE_UI_AUTH=1` is the mitigation when the machine
  is shared or reachable on a LAN; consider making it the default for packaged
  multi-user installs.
- The installer version (`trove.iss` `MyAppVersion`) is a separate string from
  `TROVE_APP_VERSION`; keep them in step at release time.
- Not changed: binding to a non-local interface is left to the operator and
  should stay behind a reverse proxy with its own auth/TLS if ever exposed.

## Deferred: encrypted account state at rest (design note)

**Status: deferred (nice-to-have).** Today the on-device account (the Ed25519
entropy, from which the recovery phrase and keys derive) is stored as plaintext
JSON under the state dir (`trove_license/state.py`). Threat: someone with
read access to that file can impersonate the account to the service. Because the
service is zero-PII and quota is server-authoritative, the blast radius is
limited (they get that account's free/paid status, not any recordings or
identity), which is why this is a nice-to-have rather than a blocker.

Proposed design when it is picked up:
- Encrypt the stored entropy with a key derived from a user passphrase via a
  memory-hard KDF (scrypt/argon2id), AEAD (XChaCha20-Poly1305 or AES-GCM) with a
  random per-file salt + nonce. Keep a plaintext header with KDF params + a
  version byte for future re-wrapping.
- The passphrase could be the same local unlock secret as `TROVE_UI_AUTH`, so a
  single secret both unlocks the UI and the key material.
- **Hard constraint:** must not destabilize the headless flow. If no passphrase
  is configured, keep today's behavior (plaintext, auto-load) so the recorder
  still starts unattended. Encryption is opt-in, with a clear one-time migration
  that re-writes the state file and never leaves both forms on disk.
- Keep the 24-word recovery phrase as the ultimate recovery path (losing the
  at-rest passphrase must not lose the account if the phrase is known).

This was kept out of Phase 4 to avoid touching the account bootstrap on the live
recorder; it is a self-contained follow-up in `trove_license/state.py` +
`account.py` with its own tests.
