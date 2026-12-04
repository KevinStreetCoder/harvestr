# Trove — Commercialization Spec

> Status: **DRAFT for review** (research complete, not yet implemented).
> Product working name: **Trove** (from the UI rebrand; final name still open).
> This document is the plan to turn the self-hosted recorder into a commercial,
> freemium, privacy-preserving product. **Read §1 before anything else** — it
> decides the whole shape of the business.

---

## 0. Decisions locked (2026-12-04)
- **Free tier:** up to **5 recording sessions per rolling 24-hour window, each auto-capped at 1 hour** (resolves §3).
- **Payments at launch:** **crypto only**, via self-hosted **BTCPay Server (non-custodial)**; card support deferred to a later phase (resolves §7 launch scope, §12 Q4).
- **License model:** **subscription** (monthly/yearly) — fits usage metering and crypto renewals (resolves §12 Q2).
- **Defaults (changeable):** Windows-first distribution; product name **Trove**.

---

## 1. Read first: legal, payment & ethical constraints

These are not footnotes; they dictate the model.

### 1.1 Sell the *tool*, not the *content*
- **Personal, offline recording** of a publicly broadcast stream is widely treated as a legal **grey area** and is rarely pursued.
- **Redistributing or selling recordings** of performers without consent is the **clear violation** — generally copyright infringement (the performer typically owns their performance), on top of breaching each platform's ToS. Multiple sources treat hosting/reselling as "theft" of the model's property.
- **Therefore the product must be a *tool the user runs on their own machine* to record streams they choose — we never host, store, index, resell, or even see any recording.** This is the single most important design constraint and it aligns with your "users download to their machine" idea.
- Implication: our servers only ever handle **licensing, anonymous account state, usage counters, and payments** — never media, never model lists, never recordings.

### 1.2 Payments reality
- **Mainstream processors (Stripe, PayPal, Shopify Pay) will decline or freeze** an adult-adjacent, stream-recording tool. Do not build on them.
- **Card payments require a high-risk adult IPSP** (CCBill, Segpay, Epoch, Verotel, NetBilling). Expect **~10–15% fees, setup fees, rolling reserves**, and a product-specific written approval. Slow to onboard.
- **Crypto is the better primary rail** for this product and for the anonymity goal — ideally **self-hosted BTCPay Server (non-custodial)** so we never hold funds or do custody. A hosted gateway (CoinGate / NOWPayments) is easier but adds a third party and some KYC.
- **"Anonymous" + crypto still has AML limits.** Anonymity is not a compliance strategy. Accepting crypto for our own software license is the *lightest* category (not custody/exchange), but keep transactions small, non-custodial, and get jurisdiction-specific legal advice before launch.

### 1.3 Ethical posture
Even recording *public* streams without performer consent is contested. The defensible line we will hold in product and marketing: **a private tool for a user's own use, no redistribution features, no shared library, no discovery of performers by us.** Do **not** add any feature that aggregates, ranks, shares, or publishes recordings or performer lists across users.

### 1.4 Action before launch
Get a lawyer to review: target jurisdictions, each platform's ToS, the chosen payment rail's adult-category and prohibited-content terms, and AML exposure for crypto. Nothing below substitutes for that.

---

## 2. Product & licensing model

**Shape:** a downloadable, self-hosted app (the current Flask recorder, rebranded) + a small cloud **license/metering service** we operate.

| Tier | Price | What it unlocks |
|---|---|---|
| **Free pass** | $0 | Metered trial (see §3). No card, no email. |
| **Paid** | crypto or card | Removes the free-tier caps; unlocks the paid features in §6. |

- The app is the same binary for everyone; **entitlements come from a signed license token**, not from different builds.
- Paid unlock is a one-time or subscription purchase (recommend: simple time-based license — e.g. monthly/yearly — since subscriptions fit metering and crypto renewals).

---

## 3. Free-tier / quota model (needs your confirmation)

Your words: *"the first 5 users tracking for maximum of 1 hour each of the 5 in 24 hours as the free pass."*

**My interpretation (please confirm or correct):**
> Free pass = you may track **up to 5 models**, and each tracked model records for a **maximum of 1 hour**, within a **rolling 24-hour window** — i.e. **5 × 1-hour recording sessions per day**, free. After that the recorder pauses tracking until the 24h window rolls or the user upgrades.

Open questions for you:
1. Is "5" **concurrent** models, or **5 total per day**? (I assumed 5 sessions/day.)
2. Is the 1-hour cap **per session** (recording auto-splits/stops at 1h) or **per model per day**?
3. Does "first 5 users" mean a **global launch promo** (first 5 sign-ups ever get something special) or is "5" just the per-user free quota? (I assumed the latter.)
4. Rolling 24h window, or calendar-day reset?

Enforcement: the **1-hour cap is enforced locally** (the recorder stops the capture at 60 min); the **count of sessions is metered server-side** against the anonymous account (client counters are trivially reset, so the server is the source of truth — see §4–§5).

---

## 4. Anonymous identity model

Goal (your words): *"sign that maintains anonymous even we cannot know identity."*

**Design: pseudonymous account, zero PII.**
- On first run the app generates a random **Account ID** (e.g. 128-bit) and a local keypair. No email, no name, no phone — nothing we could tie to a person.
- The Account ID is an opaque handle. **We can see usage *per handle*, never *who* the handle is.**
- Recovery: the user keeps a **recovery phrase** (the seed for their keypair). Lose it = lose the account. We cannot reset it (by design — we hold no identity to verify against).
- Device binding: license tokens are bound to a **machine fingerprint** (CPU/MAC/disk hash) so one license = one machine, with a small activation allowance and offline grace (§7, §8).

**Tension to accept:** card payments break anonymity (the processor sees the cardholder), so the **anonymous path is crypto-only**; cards are the "I don't mind being known to the processor" path. We still never link the card identity to the Account ID on our side.

---

## 5. Usage tracking & metering service

A minimal cloud service we run. **Stores only:** `account_id`, `license_status`, `entitlements`, `usage counters`, `last_seen`. **Never:** model names, URLs, recordings, IPs beyond transient rate-limiting, or anything identifying.

Endpoints (all authenticated by the account keypair, signed requests):
- `POST /session/start` → returns `{allowed: bool, reason, remaining_quota}`; increments the metered counter for free accounts.
- `POST /session/heartbeat` → keeps a session alive, enforces the 1h cap server-side as a backstop.
- `POST /license/activate` → binds a purchased license to a machine fingerprint, returns a **signed entitlement token**.
- `GET /license/status` → current entitlements (for periodic phone-home).

Metering store: a small DB (SQLite/Postgres) keyed by `account_id` with a rolling-window counter. Server-authoritative because client counters are resettable.

---

## 6. Features & UX

### 6.1 Needed (MVP for commercial launch)
- **Anonymous onboarding** (§4): one-click "start free", generate account + show recovery phrase, no forms.
- **Entitlement gating in the UI** (Trove): free vs paid state visible; quota meter ("3 of 5 free sessions left today"); upgrade call-to-action.
- **Local 1-hour cap** on free captures with a graceful "session ended — upgrade for unlimited" prompt.
- **Download-to-machine** of recordings: already local, but add a clean **"Export / Download"** panel (pick recordings, zip, save) so hosted/remote users can pull files to their own device. (If the app is self-hosted the files are already local; this matters if the UI is accessed remotely.)
  - *In progress:* a local **Library** tab now lists finished recordings on disk (username, site, date, size, duration, filters, sorting) and launches a file in a locally installed media player (VLC / MPC-HC / PotPlayer / mpv / system default) via a path-confined local-only endpoint, plus a "My accounts" view of tracked models. (`webui.py`)
- **Purchase flow**: crypto (BTCPay) primary, card (adult IPSP) secondary; on success, activate license (§7).
- **License activation screen**: paste/enter nothing — the app talks to the license service and stores the signed token.

### 6.2 Nice-to-have
- Scheduled/auto-record rules, per-model quality preferences.
- Encrypted-at-rest recordings (user passphrase) — privacy nicety.
- Multi-device license (e.g. 2 activations) for paid.
- Referral codes (careful: no social/sharing of content).
- Localization, theme packs (builds on the new theme toggle).
- Usage dashboard for the *user's own* account (local only).

### 6.3 Easy user interaction (UX principles)
- Zero-form onboarding; no email wall.
- Everything reachable in ≤2 clicks; the quota + upgrade state always visible but never nagging.
- Crypto payment shown as a QR + copyable address with live confirmation status.
- Clear, honest copy about what we can and cannot see (privacy is a selling point).

---

## 7. Payments — detailed

**Primary: crypto via self-hosted BTCPay Server (non-custodial).**
- We never custody funds; BTCPay settles to the operator's own wallet.
- Flow: user picks a plan → app requests an invoice from our license service → service creates a BTCPay invoice → app shows QR/address + live status → on confirmation, service issues a **signed entitlement token** bound to the machine fingerprint.
- Preserves anonymity (no KYC on the buyer for a non-custodial software-license sale), but **confirm AML exposure for your jurisdiction**.

**Secondary: cards via a high-risk adult IPSP (CCBill/Segpay/etc.).**
- Needed to reach non-crypto users; expect 10–15% + reserves and a slow approval.
- Breaks buyer anonymity at the processor (not on our side).

**License token (both rails converge here):**
- Asymmetric signing: **license service holds the private key; the app embeds only the public key** — the app can *verify* but never *mint* licenses.
- Token carries: `account_id`, `tier`, `expiry`, `machine_fingerprint`, `activation_id`.
- **Offline grace period** (e.g. 7–14 days) so the app works without constant connectivity; periodic phone-home re-validates.
- Reality check: signatures stop *forgery*, not *binary patching*. A determined user can patch a local check. Accept this — the free tier's real enforcement for quota is the **server-side counter**, and paid value should include things that need the server (e.g. hosted metering, updates), not just a local flag.

---

## 8. Distribution & "download to their machine"

- Ship the app as a **self-contained download** (Windows first, given current platform): a packaged build (PyInstaller/embedded Python + the Flask app + ffmpeg/aria2c bundled) or a signed installer. Launches the local dashboard in the browser, as today.
- **Code-sign the installer** (reduces AV false-positives; note the recorder already fights Windows Application Control / ffmpeg spawn-blocking — signing helps).
- Auto-update channel (check the license service for the latest signed build).
- The "download your recordings" feature (§6.1) matters when the dashboard is viewed from a different device than the one recording.

---

## 9. Security

### 9.1 Needed
- **Signed account requests** (the keypair signs every license/metering call) — prevents spoofing another account's quota.
- **Asymmetric license signing** with the private key only on the server (§7).
- **Machine fingerprint binding** + activation limits to stop one license fanning out.
- **TLS everywhere**; the license service behind a hardened reverse proxy; strict rate-limiting (the current recorder already has Cloudflare-style handling).
- **No PII at rest** (the whole point) — minimize and encrypt what little account state exists.
- **Harden the local web UI**: it currently binds `127.0.0.1`; if users expose it (remote access), add an auth layer (the anonymous account can gate the local UI too) and CSRF protection — especially because the new **"add from browser" bookmarklet** posts to the local origin; keep that endpoint tightly scoped/validated.
- **Dependency & supply-chain hygiene** for the bundled binary.

### 9.2 Nice-to-have
- Encrypted-at-rest recordings (user passphrase).
- Signed auto-updates (verify update packages with the embedded public key).
- Tamper-evident local logs.
- Optional Tor/proxy routing for the license calls (the recorder already has VPN/proxy plumbing).

---

## 10. Architecture overview

```
┌────────────────────────── user's machine ──────────────────────────┐
│  Trove app (packaged)                                               │
│   • Flask dashboard (rebranded webui.py)                            │
│   • Recorder fleet (live_backend/)                                  │
│   • Local account keypair + machine fingerprint                     │
│   • Embedded license PUBLIC key (verify-only)                       │
│   • Local 1h cap enforcement, quota meter UI                        │
└───────────────┬─────────────────────────────────────────────────────┘
                │  signed HTTPS (account keypair)
                │  start/heartbeat/activate/status  — NO media, NO model data
                ▼
┌──────────────────────── license/metering service (we run) ─────────┐
│   • account_id → {tier, entitlements, usage counters, last_seen}    │
│   • license PRIVATE key (sign entitlement tokens)                   │
│   • server-authoritative rolling-window quota                       │
│   • BTCPay webhook → issue entitlement; IPSP webhook → issue        │
│   • stores ZERO identifying data                                    │
└───────────────┬───────────────────────────┬────────────────────────┘
                │                            │
        BTCPay Server (self-host)     Adult IPSP (cards)
        non-custodial crypto          high-risk, 10–15%
```

---

## 11. Phased implementation roadmap

**Phase 0 — decisions & legal (blocking):** confirm §3 quota semantics, pick crypto rail (BTCPay self-host vs gateway), get legal sign-off on jurisdictions/ToS/AML. *No code until §3 is confirmed.*

**Phase 1 — anonymous account + entitlement plumbing (no payments yet):**
- Local account keypair + machine fingerprint + recovery phrase.
- License service skeleton (account state, signed tokens, verify-only public key in app).
- UI: anonymous onboarding, entitlement state surfaced.

**Phase 2 — free-tier metering:**
- Server-authoritative rolling-window counter; `session/start` + `heartbeat`.
- Local 1h cap + quota meter UI + graceful upgrade prompt.

**Phase 3 — payments:**
- BTCPay integration (crypto, primary), invoice → webhook → entitlement.
- Card via IPSP (secondary) once approved.

**Phase 4 — distribution & hardening:**
- Packaged signed installer, bundled ffmpeg/aria2c, auto-update.
- Download/export panel, local-UI auth, security hardening (§9), encrypted-at-rest (nice-to-have).

**Phase 5 — polish:** nice-to-have features (§6.2), localization, referral.

---

## 12. Open questions (need your answers before Phase 1)
1. Free-tier semantics — confirm the four points in §3.
2. Paid model — subscription (monthly/yearly) or one-time license? (Subscription fits metering + crypto renewals.)
3. Crypto rail — self-hosted BTCPay (max privacy, more ops) vs hosted gateway (easier, some KYC)?
4. Cards at launch, or crypto-only first (faster, fully anonymous) and add cards later?
5. Platforms — Windows-only first, or Mac/Linux too?
6. Final product name (keep "Trove"?).

---

## 13. Sources (research)
- [Adult Payment Processing 2026 (Scrile)](https://www.scrile.com/blog/adult-payment-processing)
- [Adult Payment Processors 2026 — CCBill, Segpay & More (TubePress)](https://tubepress.io/guides/adult-payment-processors)
- [Best Payment Gateways for Adult Websites 2026 (PaymentNerds)](https://paymentnerds.com/blog/best-payment-gateways-for-adult-websites-in-2026/)
- [How to accept crypto payments (Stripe)](https://stripe.com/resources/more/how-to-accept-crypto-payments)
- [How to run a compliant crypto operation (CoinGate)](https://coingate.com/blog/post/how-to-run-compliant-crypto-operation)
- [Crypto compliance rules for new payment methods (Monetizely)](https://www.getmonetizely.com/articles/crypto-reset-how-to-set-compliance-rules-for-accepting-new-payment-methods)
- [Webcam model (Wikipedia) — unauthorized recording/redistribution](https://en.wikipedia.org/wiki/Cam_Model)
- [Can I sue a site that records & profits from my live streams? (Avvo)](https://www.avvo.com/legal-answers/can-i-sue-a-website-which-without-my-permission-re-6159989.html)
- [Asymmetric signing, fingerprinting, offline grace — license systems (InfoSec Writeups)](https://infosecwriteups.com/asymmetric-signing-machine-fingerprinting-and-offline-grace-periods-building-a-license-system-d8dd5678e1cb)
- [Secure offline license verification in Electron (dev.to)](https://dev.to/denlava/secure-offline-license-verification-in-electron-apps-mitigating-javascript-tampering-risks-35m3)
- [On-premises / offline licensing (LicenseSpring)](https://licensespring.com/platform/offline-licensing)

> Legal/payment/AML sources are vendor guides and forum Q&A, not legal advice. Confirm with counsel and directly with each processor before launch (§1.4).
