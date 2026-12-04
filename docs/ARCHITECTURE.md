# Trove — Architecture (confirmed 2026-12-04)

Decision record for how the commercial product is shaped. Owner-confirmed. This
sits on top of `COMMERCIALIZATION_SPEC.md` (read §1 and §4 there first) and is
binding on every workstream.

## The three parts

| Part | Hosted by | Role |
|---|---|---|
| **trove.com** | Trove (us) | Marketing + account + billing site. The current `license_service/` web (`:8900`): landing, anonymous sign-up, account status, pricing. |
| **app.trove.com** | Trove (us) | A hosted **dashboard** — a *thin control plane*. Signs in, pairs with the user's local agent, sends control (track this model, start/stop, settings), shows live status/metrics. **Holds no media.** |
| **Recorder agent** | The **user's own machine** | The actual recorder (`webui.py` + `live_backend/`), packaged as a downloadable app. Does all capturing to the user's own disk. This is what the download + packaging workstreams build. |

## Hard invariants (do not break)

1. **Recording stays on the user's machine.** Trove servers NEVER record, store, proxy, index, or serve any recording or media. Hosting performers' recordings is the §1 legal red line (copyright + liability) and also breaks the privacy promise. `app.trove.com` only sends *control* and receives *status* — never media.
2. **Anonymous, strong auth — no identity.** No email, no phone, no SMS/email MFA. Strong auth is:
   - **Have:** the account **Ed25519 keypair** (generated on device) + its **24-word BIP39 recovery phrase** (the only way back in).
   - **Know (optional 2nd factor):** a user-set **passphrase** that encrypts the local key, and/or a **self-provisioned TOTP** whose seed is stored locally — anonymous, no third party.
   - The operator can see opaque `account_id`s, usage and subscriptions — **never who the user is.**
3. **Zero-PII server state.** Same as today: `account_id -> {tier, entitlements, usage counters, last_seen}`. Nothing identifying.
4. **Public repo:** never commit secrets (keys, tokens, `.env`, `.db`) — even in comments.

## How a user flows through it

1. **Sign up** on trove.com → anonymous account created in-browser (keypair + recovery phrase, key never leaves the device).
2. **Get the app:** a **Download** page hands them the packaged recorder **agent** + their license (download + packaging workstreams).
3. **Run the agent** on their machine → it records locally.
4. **app.trove.com**: they sign in (anonymous strong auth) and **pair** the hosted dashboard with their running agent, then drive it seamlessly from the web. Media stays on their disk the whole time.

## Dashboard ↔ agent pairing (design sketch — not yet built)

The hosted dashboard must reach the user's *local* agent without Trove touching media. Options to evaluate when we build it:
- **Local-origin bridge:** the browser (on app.trove.com) talks to `127.0.0.1:<agent port>` directly (the agent exposes a localhost API with a CORS/pairing token). Control + status only; media stays local. Simplest, fully private.
- **Relay with end-to-end control channel:** only if the agent isn't reachable from the browser; a thin relay passes *control* messages (never media), authenticated by the account keypair. Heavier; keep media out of it.
- **Pairing:** a one-time code / signed token binds a dashboard session to a specific local agent; the agent authenticates the account via its keypair signature.

(Preference: the local-origin bridge — it keeps everything on the user's machine and needs no media relay.)

## Entitlement enforcement & anti-abuse (both surfaces behind auth + paywall)

Both the hosted web app and the downloadable Windows agent sit behind the
anonymous strong auth AND the paywall. How enforceable each is differs, and
this must be understood honestly:

- **app.trove.com (hosted web dashboard): fully enforceable.** We run it, so
  auth + paywall are checked server-side on every request. A free/expired
  account simply cannot use paid features. No client-side bypass is possible.
- **The Windows agent (runs on the user's machine): strongly gated, not
  theoretically un-bypassable.** This is the honest limit, and it is inherent to
  ALL locally-run paid software / DRM — a determined user *can* reverse-engineer
  and patch a binary they fully control. We cannot make it "impossible to abuse"
  **without hosting the recording ourselves, which is the §1 legal red line** we
  will not cross. So we make abuse impractical, not impossible:
  1. **Server-authoritative metering.** The agent must fetch a fresh,
     short-lived, **server-signed entitlement/session token** from the license
     service to unlock recording. The free tier (5 sessions / rolling 24h, 1h
     cap) is counted **on the server**, not locally — a patched local counter
     gains nothing.
  2. **Machine-fingerprint binding + activation limits** so one license can't
     fan out across machines.
  3. **Verify-only client:** the agent embeds only the public key; it can check
     a token's signature but can never mint one.
  4. **Tamper-raising:** code-signing, integrity checks, and obfuscation raise
     the bar (they don't eliminate a determined attacker).
  5. **Make paid value depend on the server:** the premium experience (the
     hosted dashboard, cross-device sync, updates, metering history) needs
     app.trove.com, so a cracked offline agent loses what people actually pay
     for. This is the real anti-abuse lever.
- **Net:** casual and at-scale abuse are stopped; the paywall holds for normal
  users; a lone determined pirate patching their own copy is the residual risk —
  identical to every downloadable paid app, and the correct trade for keeping
  recording local (legal) and anonymous. Do not promise or build "un-patchable."

## How current work maps

- `license_service/` + `trove_license/` → trove.com **and** app.trove.com's account/licensing/metering backend (anonymous accounts, entitlements, admin — already built).
- `webui.py` + `live_backend/` → the **local recorder agent** (download + packaging workstreams make it distributable).
- **New, not yet built:** (a) the **app.trove.com dashboard** that pairs with and drives the local agent; (b) the **anonymous 2nd-factor** layer (passphrase / local TOTP) on the account.

## Open questions for later
- Exact pairing mechanism (local-origin bridge vs relay) — prototype the bridge first.
- Whether app.trove.com and trove.com are one app with two surfaces or two deployments.
- Hosting/deploy target for the two web surfaces (the recorder is never hosted).
