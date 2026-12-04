# Trove — Phase 2 Feature Research & Design

> Status: **DRAFT for owner review** (research + design complete, **nothing implemented**).
> Companion to `docs/COMMERCIALIZATION_SPEC.md`. **Read spec §1 first** — its
> legal/ethical guardrails bound every design below and are restated inline.
> This document is a design pass only. No recorder code, `webui.py`, or running
> fleet is touched by this PR; it adds this doc and nothing else.

---

## 0.1 Decisions locked (2026-12-04, owner)

- **Q1 — private capture is cleared.** Capturing a private/paid show is legal
  **when the user has paid for / has legitimate access to it**, and this framing
  has been reviewed with counsel. Feature A proceeds on that basis. The per-site
  flows still carry the platform-ToS caveat and stay best-effort (DRM risk).
- **Q3 — vault key = the BIP39 recovery phrase** (one root secret; §4.1). The
  dashboard lock is a separate in-memory gate, not a second encryption root.

Q2 and Q4–Q7 (§8) remain open.

---

## 0. What this covers

The owner asked for the next phase to be *researched and designed before building*:

1. **Private / paid-show capture** using the user's own site cookies, across **all** sites.
2. **Anonymous cross-site account linking** — a local-only credential/cookie vault.
3. **Archive-side improvements** (`universal_downloader.py` / `custom_scrapers.py`).
4. **Features "not yet thought of"** that real-user research surfaces, prioritized.

Each design bakes in the spec §1 rule: **we sell the tool, not the content.** The
user runs it on their own machine, uses **their own credentials** for content
**they have legitimate access to**, credentials are stored **locally and encrypted
and never reach our servers**, there is **no redistribution / shared library /
cross-user discovery**, and anything touching private/paid content carries an
explicit ToS/legal caveat.

---

## 1. Architecture summary — how the pieces fit today

Trove is already a two-part system exactly as spec §10 describes: a local app the
user runs, and a tiny cloud license/metering service that only ever sees an opaque
account handle.

### 1.1 The local app

```
┌──────────────────────────── user's machine ────────────────────────────┐
│  webui.py            Flask dashboard (rebrand "Trove"): live cards +     │
│                      KPI charts/sparklines, Alerts feed, /add            │
│                      bookmarklet, Library tab (local recordings +        │
│                      "My accounts"), theme toggle. INDEX_HTML is a       │
│                      module-level string → restart to see UI edits.      │
│                                                                          │
│  live_recording.py   LiveManager: owns the model fleet, persists it to   │
│   (LiveManager)      downloads/live_models.json (atomic), bulk status    │
│                      pollers per site, add/remove/start/stop, snapshot   │
│                      builder for the dashboard.                          │
│                                                                          │
│  live_backend/streamonitor/                                             │
│    bot.py            Bot(Thread) base: per-model run loop (poll status → │
│                      record on PUBLIC → back off), the no-delete policy, │
│                      free-disk floor, drive-hold logic, and — key for    │
│                      Phase 2 — a built-in cookie plumbing:               │
│                        self.cookies (RequestsCookieJar|dict)             │
│                        self.cookieUpdater (callable)                     │
│                        self.cookie_update_interval (seconds)             │
│    sites/*.py        One class per site (Chaturbate, StripChat,          │
│                      CamSoda, BongaCams, StreaMate, MyFreeCams,          │
│                      ManyVids, SwagLive, Fansly, …). getStatus() →       │
│                      Status enum; getVideoUrl() → HLS URL for ffmpeg.    │
│    downloaders/      ffmpeg.py + hls.py. BOTH already inject             │
│                      self.cookies into the capture (ffmpeg via           │
│                      `-headers Cookie: …`, hls.py into the requests      │
│                      fetch).                                             │
│    utils/cf_session.py  curl_cffi session w/ TLS impersonation, rate     │
│                      buckets, Cloudflare handling; proxy_pool +          │
│                      vpn_rotator plumbing.                               │
│                                                                          │
│  universal_downloader.py   The ARCHIVE engine: YtdlpEngine, SiteRegistry,│
│                      UniversalDownloader, and AtomicJsonStore-backed     │
│                      DownloadHistory / FailedHistory / DeferredQueue.    │
│  custom_scrapers.py  ~40 site scrapers (KVS tube family, Recordbate,     │
│                      Archivebate, Coomer/Kemono, RedGifs, X.com, Reddit, │
│                      Fapello, Erome, CamShowArchives, …) on a SiteScraper│
│                      ABC with probe()/enumerate()/extract_stream().      │
│  secret_store.py     Machine-local, gitignored, masked per-namespace     │
│                      credential store (env-var override → secrets.json). │
│  dedupe.py / disk_manager.py / video_repair.py / site_health.py          │
│                                                                          │
│  trove_license/      Phase-1 anonymous account (Ed25519 keypair,         │
│                      account_id = H(pubkey), BIP39 24-word recovery      │
│                      phrase as the single root secret, machine           │
│                      fingerprint), signed-request helper, verify-only    │
│                      entitlement-token checker (embeds service pubkey),  │
│                      EntitlementManager.can_start_session()/.entitlements│
│                      (). State in %APPDATA%\Trove\account.json.          │
└───────────────┬──────────────────────────────────────────────────────────┘
                │ signed HTTPS (account keypair) — NO media, NO model list
                ▼
┌──────────────── license_service/ (we run; Phase-1 complete) ──────────────┐
│  FastAPI + Postgres (SQLAlchemy + Alembic). Zero-PII: account_id →         │
│  {tier, entitlements, usage counters, last_seen}. Server-authoritative     │
│  rolling-window quota (5 sessions / 24h), 1h cap backstop via heartbeat,   │
│  private key mints entitlement tokens, GET /pubkey exposes the verify key. │
│  /session/start, /session/heartbeat, /license/activate, /license/status.   │
└────────────────────────────────────────────────────────────────────────────┘
```

### 1.2 The two capture paths, and where they already touch auth

- **Live recorder** (`live_backend/`): one `Bot` thread per tracked model. The run
  loop in `bot.py` records only when `getStatus()` returns `Status.PUBLIC`; a
  `Status.PRIVATE` is logged and slept on, **never captured** today. This is the
  single most important fact for Feature A: private-show capture is a *new code
  path*, not a config flag.
- The base `Bot` **already carries cookies into a capture.** `ManyVids` is the
  working template: it builds a `RequestsCookieJar`, sets `cookieUpdater` +
  `cookie_update_interval = 120`, and both downloaders read `self.cookies`. So the
  plumbing to attach an authenticated session to a capture exists; what's missing
  is (a) a place to *store* the user's imported session securely, (b) a per-site
  path that uses it to resolve a **private** stream, and (c) validation/refresh.
- **Archive engine** (`universal_downloader.py` / `custom_scrapers.py`): already
  has first-class auth. `SiteScraper` takes a `cookies_file`, `load_netscape_cookies()`
  parses Netscape `cookies.txt`, `COOKIE_DOMAIN` filters per site, and the **X.com
  scraper already implements the exact credential pattern Phase 2 should
  generalize**: `_stored_creds()` (from `secret_store`), `_cookie_creds()` (from the
  jar), `_creds()` (merge, jar-first), `_check_auth()`, and an `auth_hint()` that
  tells the user what's missing **without ever echoing a secret value**.

The headline for Phase 2: **the auth machinery is already present in three places
(bot.cookies, secret_store, the X.com scraper). The work is to unify it into one
encrypted, anonymous, local vault and extend the live side to use it for private
shows — not to invent it from scratch.**

---

## 2. Research findings (what users of these tools actually want)

Sourced from project READMEs and issue trackers (the highest-signal source for
real pains), a commercial tool's reviews, and self-hosted / media-server
communities, Dec 2026. Each claim carries a primary source. Single-opinion vs
widely-repeated is flagged. Reddit was largely un-indexable this pass, so casual
feature-voting is under-represented and some "wishes" are inferred from tool
architecture — noted where it matters.

### 2.1 Live recorder — features & pains

- **Table stakes:** add-a-model → auto-record losslessly on online, across many
  sites, in a web UI, with quality/framerate selection and Docker. A tool missing
  any of these reads as a step backward. (StreaMonitor, chaturbate-dvr, CTBrec
  READMEs.) Trove already clears this bar.
- **Private/ticket/paid-show capture is a top, repeatedly-requested differentiator,
  and the universal method is injecting your own logged-in session cookie.**
  chaturbate-dvr documents cookies + User-Agent *"for recording private shows
  (`sessionid`)"* ([README](https://github.com/teacat/chaturbate-dvr)). It is a
  recurring request *and* a recurring failure: "record private shows" (#137),
  "private mode not working" (#132), "How to make the cookies persistent?" (#150)
  ([issues](https://github.com/teacat/chaturbate-dvr/issues)). Users explicitly ask
  whether loading cookies can record **paid StripChat ticket shows** after purchase
  (StreaMonitor [#364](https://github.com/lossless1024/StreamONitor/issues/364));
  no maintainer answered, and a paid auto-buy-and-record service was hawked in the
  thread — demand outstrips what cookies reliably deliver). CTBrec has a dedicated
  "Are ticket / gold / private shows supported?" FAQ entry.
- **Cloudflare / anti-bot is the single most-discussed reliability problem**,
  especially on VPS/datacenter IPs (chaturbate-dvr #154, 24 comments; #135 "bypass
  cloudflare on VPS"). Fixed with residential routing + persistent `cf_clearance`
  + matching UA, not CAPTCHA-solving. **Trove already handles this** (cf_session TLS
  impersonation, proxy_pool, vpn_rotator — see project memory).
- **Token/key rotation breaks StripChat** ("mouflon" keys: StreaMonitor #385/#359/
  #361/#372) and **"no audio" recordings recur on Chaturbate** (#381/#369/#346).
  Trove has independently hit and fixed both (per project memory) — external
  corroboration that these are category-wide, not Trove bugs.
- **DRM is an emerging existential threat and lands on paid streams first**
  (StreaMonitor #382: "DRM is coming, starting with paid streams"). **This directly
  constrains Feature A:** cookie-based private capture must be framed best-effort
  and per-site, because the exact content users most want is first in line for DRM,
  which cookies cannot defeat.
- **Scale brings crashes with loss of the model list/settings** (CaptureGem
  Trustpilot: crash after 7–9 simultaneous streams dropped 15–20 configured
  models). Monitoring is deliberately serialized to avoid blocks (CTBrec docs).
  Disk is the first hard wall. Trove's atomic `live_models.json`, free-disk floor,
  and no-delete policy already target exactly these.
- **Under-served in open source:** notifications (nobody implements them despite
  being asked for), compact/dense views at scale (chaturbate-dvr #130), and
  "record-until" conditions (#133).

### 2.2 Archive / downloader — features & pains

- **Table stakes:** durable hash-keyed history that skips already-downloaded files,
  automatic resume, hash-based dedup, concurrency with per-site rate caps, and
  cookie/login import; username/creator + single-post + favorites as input units.
  Comparison tables are built around these (kumono vs KToolBox vs gallery-dl;
  gallery-dl notably has *no* built-in concurrency). Trove already has
  DownloadHistory/FailedHistory/DeferredQueue, dedupe.py, and cookie support.
- **Dominant reliability failures:** (1) site redesigns breaking extractors
  (gallery-dl FurAffinity "Modern Theme" `IndexError`); (2) Cloudflare/DDoS-Guard
  403s, fixed via cookies + **browser impersonation**, not bypass; (3) rate-limit
  429s that persist even at concurrency 1 (bunkr); (4) **domain churn** (Coomer
  party→su→st) silently breaking tools; (5) stale installs failing silently.
- **Most user-visible "errors" are HTTP codes echoed from the site, not tool bugs.**
  cyberdrop-dl explicitly teaches users to distinguish "site said no" (403/404/429)
  from "we failed to parse." **Opaque "Download Error (Non-Retryable)" is a
  dealbreaker.** Trove already has the right primitive — `ScraperDriftError`
  ("HTTP 200 but the markup the scraper parses is gone") — but it isn't surfaced to
  the user as an *attributable* state yet.
- **Cookies are essential and the pain is operational:** rotation (export from a
  fresh private window or they invalidate), "database is locked" when the browser
  is open, and **user-agent must match the cookie source**. gallery-dl offers
  `cookies-update` (write refreshed cookies back). Cookies alone sometimes fail
  without matching TLS/browser impersonation.
- **Queue/history UX wants:** three explicit states (never / completed-skip /
  failed-retryable), a one-command **"retry failed"** separate from force
  re-download, visible+overridable caching (silent caching is a top "it's broken"
  confusion), and attributable failure reasons.
- **Redesign coping → implied wishlist:** modular per-site extractors updatable
  independently of core, auto-update / stale-version warnings, and
  **overridable site definitions** (base URL / selectors) so a domain change or
  minor markup shift is patched without a full release.

### 2.3 UX, privacy & local library

- **Dark mode + mobile responsiveness are table stakes**, but *low-friction setup
  and good defaults matter more* — rough UIs and complex onboarding are the top
  reasons self-hosted tools get abandoned ("only enthusiasts will put up with
  rough UIs"). Phones are often treated as **view/monitor-only** (touch drag-drop
  is awkward). Trove's rebrand already did dark/light + responsive.
- **Local library expectations (stash is the reference adult organizer):**
  pre-generated **scrubber preview sprites** (slow/missing scrubbing previews are
  the #1 Plex/Jellyfin frustration), **hover-preview wall/grid**, in-browser HTML5
  player **plus one-click open-in-external-player** (VLC/MPV/PotPlayer/DeoVR — a top
  stash request), tags + saved filters + favorites + a usage ("O") counter, scene
  markers, and **perceptual-hash dedup**. Expected org model is **folders (structure)
  + tags (cross-cutting)** with an "unsorted/new" staging area. Trove's Library tab
  already lists recordings and launches an external player, path-confined; it has
  **no local thumbnails/sprites** yet (confirmed gap).
- **Privacy is a selling point, and the bar is high.** This audience expects **zero
  telemetry/phone-home, no account/email to use the core tool, all data local, and
  obvious disclosure of any network call.** stash states it outright: "We DON'T want
  to know who our users are." Vault apps normalize **at-rest encryption
  (AES-256/ChaCha20), PIN/biometric lock, and even decoy vaults.** Direct
  implication: **store site credentials encrypted locally; plaintext would be a
  serious objection**, and give the dashboard a lock / quick-hide.
- **Licensing attitudes:** privacy self-hosters are hostile to paid *closed-source*
  and to per-launch call-home DRM, yet a majority will pay *something* (FUTO
  self-selected survey: >94%, ~$18 avg — indicative only). Acceptance hinges on
  **one-time-or-clearly-valued purchase, offline/grace-period activation with
  machine fingerprinting (no mandatory per-launch server call), paying only for
  clearly-local value, and anonymous/crypto payment.** This is *exactly* Trove's
  Phase-1 design (anon Ed25519 + BIP39 + offline grace). **The licensing stance and
  the privacy stance must stay consistent** — anything that reads as
  surveillance-for-DRM triggers the same backlash as telemetry.

---

## 3. Feature A — Private / paid-show capture via the user's own cookies (all sites)

> **Guardrail (spec §1):** this is a tool the user runs on their own machine to
> capture a **private/paid stream they themselves have legitimately paid for or
> been granted access to**, using **their own logged-in session**. Cookies are
> stored **locally, encrypted, and are never transmitted to our servers** (the
> license service never sees them — spec §5). Trove adds **no** feature to share,
> aggregate, or redistribute private recordings. Each site's private-capture flow
> surfaces an explicit **ToS/legal caveat** at enable time (§3.5). Capture is
> **best-effort and will degrade** as sites add DRM (research 2.1).

### 3.1 The mechanism, generalized

Introduce a per-site **session** concept that any bot can attach, built on the
plumbing that already exists (`Bot.cookies`, `cookieUpdater`, the ffmpeg/hls cookie
injection, and the X.com `_creds()` pattern).

New module `trove_sessions/` (app-side, ships with the recorder):

```
trove_sessions/
  vault.py        Encrypted local store (see Feature B §4). get(site) -> Session | None
  models.py       @dataclass Session: site, cookies (name→value), user_agent,
                  label (masked display, e.g. "cb:ab•••yz"), imported_at,
                  last_validated_at, status ("valid"|"expired"|"unknown"),
                  scope ("public_only"|"private_ok").  No raw identity stored.
  importers.py    cookies.txt (Netscape) + browser import + manual key/value.
  providers.py    SiteSessionProvider: given a Bot, inject the right cookies +
                  matching UA; own the refresh/write-back loop.
```

Each `sites/*.py` class gains two **optional** capability hooks (default: not
supported, so nothing changes for sites that don't opt in):

```python
class Bot:
    # Capability flags (class-level; default False)
    supports_session_auth: bool = False   # can use an imported session at all
    supports_private_capture: bool = False # can resolve a PRIVATE stream when authed

    def attach_session(self, session: "Session") -> None:
        """Load an imported session: set self.cookies (jar) + matching UA.
        Default impl handles the common case (cookie jar + UA)."""

    def getPrivateVideoUrl(self) -> Optional[str]:
        """Resolve the private/paid stream URL for an AUTHORIZED viewer.
        Default: return None (not supported)."""
```

### 3.2 Import paths (all local)

Three importers, mirroring what the research says users actually do:

1. **Browser import** (preferred UX): read cookies for a chosen domain from the
   user's local browser profile (Chrome/Firefox/Edge), the `--cookies-from-browser`
   model. Use a vetted library (`browser_cookie3`) or Trove's own reader. Surface
   the known traps up front (research 2.2): *close the browser first ("database is
   locked")*, and **pin the UA to the browser the cookies came from** — store the
   UA in the `Session` and send it on every request/capture.
2. **Paste `cookies.txt`** (Netscape). The archive side already has
   `load_netscape_cookies()` — lift it into `trove_sessions/importers.py` so both
   sides share one parser. Handles the "missing magic header" case already.
3. **Manual key/value** for the one or two tokens a site needs (e.g. Chaturbate
   `sessionid`), for users who'd rather paste one value than a whole jar.

On import: validate immediately (§3.4), show a masked label, store encrypted
(Feature B). **Never** display or log the raw value (follow `secret_store.mask()`
and the X.com `auth_hint()` precedent).

### 3.3 Attaching a session to a capture

- At bot creation / when a session is added, `SiteSessionProvider` calls
  `bot.attach_session(session)`, which sets `bot.cookies` (a `RequestsCookieJar`)
  and the matching UA header. Both downloaders already carry `self.cookies` into
  ffmpeg/hls, so **public** captures immediately benefit (some sites serve higher
  quality or bypass soft geo-gating to a logged-in session).
- **Private capture path (new):** extend the run loop so that when
  `getStatus() == Status.PRIVATE`, the bot has a `private_ok` session, and the user
  has enabled private capture for that model, the loop calls
  `getPrivateVideoUrl()` (authenticated) instead of skipping. If it returns a URL,
  record exactly as today (same ffmpeg/hls path, same no-data watchdog). This is a
  bounded, opt-in addition — the default PRIVATE behavior (skip + sleep) is
  unchanged.
- **Metering interaction:** a private capture is still a "session" for quota — call
  `EntitlementManager.can_start_session()` and `/session/start` exactly as a public
  capture does. The 1-hour free cap (`MAX_SESSION_SECONDS`) applies unchanged. The
  server still sees only `account_id` + counters, never the model or that it was
  private.
- **Refresh / write-back:** reuse `cookie_update_interval` + `cookieUpdater`. After
  a capture or on an interval, persist refreshed cookies back to the vault
  (gallery-dl's `cookies-update` pattern) so a session survives restarts — directly
  answering chaturbate-dvr #150 "how to make cookies persistent?".

### 3.4 Validation & expiry

- `Session.validate()` per site (the X.com `_check_auth()` precedent): a cheap
  authenticated request that distinguishes **valid**, **expired/needs re-import**,
  and **blocked (anti-bot)**. Store `last_validated_at` + `status`.
- When a private capture fails auth, mark the session `expired`, raise a
  dashboard alert ("your StripChat session expired — re-import to keep capturing
  private shows"), and **fall back to public-only** — never silently retry into a
  403 loop (the archive research's "attributable failure" lesson applies here too).
- A non-echoing `session_hint(site)` tells the user what to do, modeled on
  `auth_hint()` — never prints a cookie value.

### 3.5 Per-site notes (capability matrix — all require the user's own paid access)

| Site | Session mechanism | Private/paid capture outlook |
|---|---|---|
| **Chaturbate** | `sessionid` cookie (+ `cf_clearance`/UA for Cloudflare, which Trove already manages). | Private/ticket shows resolvable to an authorized viewer via the existing `get_edge_hls_url_ajax` path *with* the authed session; today `getStatus` maps `private/hidden`→PRIVATE and bails. **Feasible, best-effort.** Watch the "no audio" issue (project memory) — verify audio on private captures too. |
| **StripChat** | logged-in cookies; stream still mouflon-encrypted and **tokens are IP-bound** (`tokens_ip_bound=True`), so a VPN rotation kills a private capture — must restart on the same exit. | `private/groupShow/p2p/virtualPrivate` already mapped to PRIVATE. Ticket/paid capture is what **DRM targets first** (StreaMonitor #382/#364). **Design it, flag it as most likely to break.** |
| **CamSoda** | logged-in cookies. | Private/true-private shows gated; resolvable to an authed viewer. **Feasible.** |
| **BongaCams** | logged-in cookies (master playlist sometimes lacks BANDWIDTH — Trove already tolerates via `_m3u8_loads_lenient`). | Private shows gated; **feasible, per-site verification needed.** |
| **StreaMate / PepperCams / PornHubLive aliases** | logged-in cookies; bulk status works well here. | Private/"gold" shows; **feasible.** |
| **MyFreeCams** | logged-in cookies; MFC is finicky (18+ interstitial, often reads OFFLINE). | True-private/spy modes; **feasible but fragile — validate carefully.** |
| **ManyVids Live** | **already cookie-driven** (`updateMediaCookies`, CloudFront policy cookie). | The cleanest fit — private/paid floors should work by extending the existing cookie flow. |
| **SwagLive** | login gives `paid-stream-token`/`agora-recuring-token`. | **Out of scope for A:** live is token-gated **WebRTC (BytePlus/Agora/Tencent), not HLS** — no recordable manifest even authenticated. Would need a WebRTC/HTTP-FLV capture path (separate project). Document as "status-only." |
| **Fansly Live** | logged-in cookies/bearer. | Private/subscriber streams; **feasible, per-site verification needed.** |

**General rule for every row:** Trove only ever *uses the viewer's own authorization*
to fetch what that viewer could already watch in a browser. It performs no payment,
no ticket auto-buy (the paid-service niche in StreaMonitor #364 is explicitly **not**
something Trove builds), and no access it wasn't granted.

---

## 4. Feature B — Anonymous cross-site account vault

> **Guardrail (spec §1, §4):** one **local-only, encrypted** vault of the user's
> own site sessions. **Nothing identifying ever leaves the machine.** The vault is
> keyed to the Phase-1 anonymous account; the license service continues to see only
> `account_id` + counters (spec §5). No credential, cookie, site, or model name is
> ever transmitted to us.

### 4.1 The vault

`trove_sessions/vault.py` — one encrypted file at `%APPDATA%\Trove\vault.enc`
(override `TROVE_STATE_DIR`, as Phase 1 does for `account.json`):

- **Encryption key derived from the BIP39 recovery phrase** (**DECIDED** — owner,
  2026-12-04; Q3) that Phase 1 already
  generates as "the single root secret" (`trove_license/mnemonic.py`,
  `account.py`). Derive a vault key via HKDF from the account seed (a distinct
  info-label from any signing use). This gives **one root secret** for the whole
  product: the same 24 words that recover the account also decrypt the vault, so
  there is nothing extra to identify or recover, and losing the phrase loses the
  vault (consistent with spec §4's "we cannot reset it — by design").
- Payload: a map `site -> Session` (§3.1). At rest: authenticated encryption
  (AES-256-GCM or ChaCha20-Poly1305 via `cryptography`, already a dependency from
  Phase 1). File is `chmod 0600` (as `secret_store` does).
- `secret_store.py` is **superseded for new credentials** by the vault but kept
  working: migrate its contents on first run and have `get_all(namespace)` read the
  vault first, file second, so the X.com scraper keeps working unchanged.

### 4.2 "Connected accounts" UI (extends the existing "My accounts" view)

The Library tab already renders a "My accounts" view from `live_models.json`
(`TROVE_LIVE_MODELS_PATH`). Add a **Connected accounts** panel that lists, per site:

- site, **masked** session label, status (valid / expired / none), last validated,
  scope (public-only / private-ok), and actions: **Import**, **Re-import**,
  **Validate now**, **Remove**.
- Never shows a raw cookie/credential. Mirrors `secret_store.status()` — set/unset,
  source, masked only.
- An explicit, one-time per-site **consent/ToS notice** before enabling private
  capture (§3.5).

### 4.3 Cross-site model identity (local only)

A frequently-requested feature (StreaMonitor #362 "multi-platform model"): let the
user group the same performer's handles across sites into one local identity, so
the dashboard and archive treat them together. This is **purely local metadata**
in `live_models.json` — no lookup service, no cross-user data, nothing that
"discovers performers by us" (spec §1.3 forbids that). It composes naturally with
the archive's existing username-variant logic.

### 4.4 Privacy properties (how this stays anonymous)

- The vault and connected-accounts data **never go to the license service.** The
  only thing that phones home remains the signed account/metering call, which
  carries `account_id` and quota, per Phase 1 — no sites, no models, no sessions.
- Add a **dashboard lock / quick-hide** and make the vault require the account to
  be unlocked (phrase-derived key held in memory for the session). This matches the
  vault-app discretion bar the research found, and hardens the local UI that spec
  §9 already flags for exposure.

---

## 5. Feature C — Archive-side improvements (`universal_downloader.py` / `custom_scrapers.py`)

Grounded in the existing code (which is already mature) and the archive research
(2.2). Guardrail: the archive downloads **past content the user has legitimate
access to**, to **their own machine**; cookies are the user's own, stored via the
same encrypted vault; no redistribution.

### 5.1 Attributable failure states (highest-value, low-risk)

The research's clearest lesson: users must know **why** something failed, and
opaque non-retryable errors destroy trust. Trove already has the needed primitive
(`ScraperDriftError`) and the stores (`FailedHistory`, `DeferredQueue`). Surface
three explicit states and a reason taxonomy in both the CLI summary and the
dashboard:

- **never-downloaded** / **completed (skip)** / **failed (retryable)** — distinct,
  with counts.
- Reason classes: **site-HTTP** (403/404/429 — "the site said no; try cookies or a
  slower rate"), **parser-drift** (`ScraperDriftError` — "the site changed its page;
  update Trove or report this site"), **auth/cookie-expired** ("re-import your
  session"), **network**, and **unknown** (the only class flagged as a Trove bug).
- A one-action **"retry failed"** (drains `FailedHistory`/`DeferredQueue`), separate
  from a **force re-download** (`--ignore-history`). Both intents already half-exist;
  make them first-class and visible.

### 5.2 Unified cookie/vault support

- Route `SiteScraper.cookies_file` and the X.com `_creds()` path through the Feature
  B vault, so the archive and the live recorder share **one** place the user
  manages sessions. `COOKIE_DOMAIN` already scopes cookies per site.
- Pair cookies with **browser impersonation** on the archive side (research: cookies
  alone fail without matching TLS/UA). `cf_session`'s curl_cffi impersonation
  already proves the pattern on the live side; offer the archive an impersonating
  session (or `yt-dlp --impersonate`) for sites that need it, and pin the UA to the
  imported session's UA (§3.2).

### 5.3 Resilience to site change & domain churn

- **Overridable site definitions:** let base URLs / mirror hosts for churny sites
  (e.g. Coomer party→su→st) come from a small `site_overrides.json` (mirroring the
  existing `site_proxies.json` / `STRMNTR_SITE_PROXIES` pattern) so a domain change
  is a data edit, not a code release.
- **Drift as a signal, not a silent empty result:** `ScraperDriftError` is already
  raised instead of returning `[]`; surface it as a per-site **health** state in
  `site_health.py` and the dashboard ("CamwhoresTV: markup changed — likely needs an
  update"), so breakage is visible and attributable rather than looking like "the
  profile is empty."
- **Stale-version signal:** a lightweight "your build is N days old / a newer signed
  build exists" check (ties into spec §8 auto-update) so users on stale installs
  aren't failing silently (research's recurring yt-dlp/gallery-dl lesson).

### 5.4 Coverage, dedup & throughput

- **Perceptual-hash dedup** option alongside the existing exact-hash `dedupe.py`
  (stash/DataHoarder expectation) — catches re-encodes and mirror dupes the exact
  hash misses. Opt-in (it's CPU-heavier).
- **Per-site concurrency + rate caps** surfaced as config (the engine has the
  controls; make them legible, as cyberdrop-dl's per-domain `rate_limit` does), so
  429-prone sites (bunkr-style) can be throttled without throttling everything.
- **Visible, overridable caching:** if/where the archive caches probe results,
  expose the TTL and a "bypass cache" action — silent caching is a top "it's broken"
  confusion (research 2.2).

---

## 6. Features "not yet thought of" — prioritized

Backend (B) / Frontend (F). "Needed" = closes a table-stakes gap or a safety/
privacy gap the research flags; "Nice" = clear upside, not blocking.

### 6.1 Needed

- **(F) Local thumbnails + scrubber preview sprites for the Library.** Confirmed
  code gap: live cards have a remote `thumb_url`, but recorded files have **no local
  poster/sprite**. Slow/missing scrubbing previews are the #1 media-server
  frustration (research 2.3). Generate posters + sprite strips with ffmpeg as a
  background job on capture completion; budget ~0.5 MB/recording for sprites.
- **(B) Audio-presence verification as a success criterion.** CB silent-recording
  is a category-wide failure (research 2.1) and a known Trove pain (memory). Treat
  "has an audio stream" as part of ffprobe success-checking, and flag silent
  captures in the Library rather than passing them as clean.
- **(F) Notifications / alerts.** The clearest open-source gap (nobody ships them).
  Trove already has an Alerts feed; extend to optional desktop/webhook notify on
  "model went live", "private capture started", "session expired", "disk low".
  Local/opt-in only (no third party by default — privacy).
- **(F+B) Dashboard lock / quick-hide + at-rest credential encryption.** The vault
  (Feature B) covers credentials; add a UI lock and a discreet/neutral window-title
  option. Directly from the privacy research — plaintext credentials or an
  always-open explicit UI are real objections for this audience.
- **(B) Crash-safe fleet state (verify & harden).** Losing a model list on a crash
  is a severe reported pain even at ~20 models (research 2.1). Trove's atomic
  `live_models.json` already targets this; add a timestamped backup-on-write and a
  restore path so a corrupt write can never lose a 1000+ model list.
- **(F) Filename/folder templating + compact view.** Both are concretely requested
  (chaturbate-dvr #129 pattern, #130 compact). Templating also underpins the
  folders+tags library model.

### 6.2 Nice-to-have

- **(F) Richer library: tags + saved filters + favorites + a usage counter**, a
  folders-for-structure + tags-for-cross-cutting model with an "unsorted/new"
  staging view, and an in-browser HTML5 player with the sprite scrubber (the
  external-player handoff already exists). Stash-grade, but a large surface — stage
  it.
- **(F) Record-until / duration & filesize splitting** (chaturbate-dvr #133/#128).
- **(B) Post-processing: trim dead/offline time** from captures (CaptureGem's
  monetized feature; CPU-aware, opt-in).
- **(F) Scheduling / per-model quality & auto-record rules** (spec §6.2).
- **(B) Multi-device license** (2 activations) — fits the Phase-1 token model
  (spec §6.2).
- **(F) Localization / theme packs** — builds on the existing theme toggle.
- **(B) VR/SBS polish** — Trove already has SCVR/DCVR; align capture quality with
  the VR demand the research found.

**Explicitly NOT proposed (spec §1.3 forbids):** any shared/cross-user library,
performer discovery/ranking by us, a hosted recording service, ticket auto-buy, or
anything that redistributes or aggregates recordings across users.

---

## 7. Phased implementation plan (proposed — for owner sign-off)

Ordered to land safety/plumbing before the risky, DRM-threatened parts, and to keep
each step shippable without touching the running fleet until tested in a worktree.

- **P2.1 — Session vault foundation (Feature B core).** `trove_sessions/vault.py`
  (phrase-derived key, AES-GCM/ChaCha20, 0600), `models.py`, `importers.py`
  (lift `load_netscape_cookies`; add browser import + manual). Migrate
  `secret_store`. Unit tests, no UI, no capture changes. *Lowest risk, unblocks
  everything.*
- **P2.2 — Connected-accounts UI + validation (Feature B surface).** Panel in the
  Library/accounts view, masked labels, Import/Validate/Remove, per-site consent
  notice, dashboard lock. No private capture yet.
- **P2.3 — Public-session attach + archive vault unification (Feature A/C bridge).**
  `attach_session()` default impl (cookies+UA into existing plumbing); route the
  archive's cookie paths through the vault; add browser impersonation on the archive
  side. Measurable win (logged-in quality/access) with no new capture path.
- **P2.4 — Private capture, per site, opt-in (Feature A).** Add
  `supports_private_capture` + `getPrivateVideoUrl()` and the PRIVATE run-loop
  branch, **one site at a time**, starting with the cleanest fits (ManyVids,
  Chaturbate, CamSoda), each behind an env/opt-in flag and verified live in a
  worktree. StripChat/Fansly last (DRM risk). Audio-verify private captures.
- **P2.5 — Archive attributable failures + resilience (Feature C).** Three-state +
  reason taxonomy in CLI and dashboard, retry-failed action, drift→health signal,
  `site_overrides.json`, stale-version check.
- **P2.6 — Library thumbnails/sprites + audio verification + notifications
  (Needed §6.1).** Background ffmpeg poster/sprite job, ffprobe audio-presence gate,
  alert extensions.
- **P2.7 — Nice-to-haves (§6.2)** as capacity allows.

Each phase: build in a worktree, verify against a real site logged-in with a test
account where possible, never disturb the port-7860 fleet, and gate anything new
behind a default-off flag until proven (the project's established pattern — e.g.
`STRMNTR_CB_AUDIO`).

---

## 8. Open questions for the owner (please answer before P2.1)

1. ~~**Private-capture scope & legal posture.**~~ **RESOLVED (owner, 2026-12-04):**
   private capture is legal **when the user has paid for / has legitimate access**,
   cleared with counsel. Feature A proceeds on that basis, behind opt-in flags + the
   per-site ToS caveat, framed best-effort (DRM-threatened).
2. **Consent/attestation UX.** Is a one-time per-site "I have legitimate paid access
   and accept this may violate the platform's ToS" acknowledgement the right bar,
   or do you want it per-model / per-capture?
3. ~~**Vault key = recovery phrase.**~~ **RESOLVED (owner, 2026-12-04):** derive the
   vault key from the Phase-1 BIP39 phrase (one root secret; lose the phrase = lose
   the vault). The dashboard lock is a separate in-memory gate, not a second
   encryption root.
4. **Browser cookie import dependency.** Acceptable to bundle `browser_cookie3`
   (reads local browser SQLite) for one-click import, or keep it to paste-cookies.txt
   + manual only (fewer deps, less "reads my browser" optics)?
5. **StreaMate for private shows?** Several sites are feasible; confirm the priority
   order for P2.4 (proposed: ManyVids → Chaturbate → CamSoda → BongaCams/StreaMate →
   MyFreeCams → Fansly → StripChat).
6. **Library depth.** How far toward stash-grade (tags/filters/favorites/perceptual
   dedup/in-browser player) do you want to go in Phase 2 vs. defer — i.e. is the
   Library a monitoring convenience or a full local organizer?
7. **SwagLive live capture.** Worth a separate spike for a WebRTC/HTTP-FLV capture
   path (today it's status-only), or leave live SWAG out and keep it archive-only?

---

## 9. Sources

Live recorders: [StreaMonitor](https://github.com/lossless1024/StreamONitor) +
[issues](https://github.com/lossless1024/StreamONitor/issues),
[chaturbate-dvr](https://github.com/teacat/chaturbate-dvr) +
[issues](https://github.com/teacat/chaturbate-dvr/issues),
[Recordurbate](https://github.com/jeffkerby/Recordurbate),
CTBrec docs (ticket/private FAQ), CaptureGem
[ProductHunt](https://www.producthunt.com/products/capturegem/reviews) /
[Trustpilot](https://uk.trustpilot.com/review/capturegem.com),
StreaMonitor [#364 paid-ticket capture](https://github.com/lossless1024/StreamONitor/issues/364),
[#382 DRM](https://github.com/lossless1024/StreamONitor/issues).
Archivers: [cyberdrop-dl FAQ](https://script-ware.gitbook.io/cyberdrop-dl/frequently-asked-questions),
[gallery-dl README](https://github.com/mikf/gallery-dl) +
[PR #110 drift](https://codeberg.org/mikf/gallery-dl/pulls/110),
[yt-dlp #13445 cookie rotation](https://github.com/yt-dlp/yt-dlp/issues/13445),
[kumono docs](https://docs.rs/crate/kumono/0.77.0),
[OnlyFans-Cookie-Helper](https://github.com/M-rcus/OnlyFans-Cookie-Helper),
[Ovear/kemono-dl](https://github.com/Ovear/kemono-dl).
UX/privacy/library: [stash #1800](https://github.com/stashapp/stash/discussions/1800) +
[stash](https://github.com/stashapp/stash),
[Plex preview-thumbnail frustration](https://forums.plex.tv/t/video-preview-thumbnails-load-very-slowly/831760),
[Jellyfin slow scrubber](https://forum.jellyfin.org/t-video-scrubber-extremely-slow),
[license design (asymmetric + offline grace)](https://infosecwriteups.com/asymmetric-signing-machine-fingerprinting-and-offline-grace-periods-building-a-license-system-d8dd5678e1cb),
[FUTO willingness-to-pay](https://futo.org/blog/shifting-perspectives-on-open-source).

> Legal/ToS/AML sources are vendor guides and forum Q&A, not legal advice. Private
> capture, in particular, needs counsel review per spec §1.4 before launch.
