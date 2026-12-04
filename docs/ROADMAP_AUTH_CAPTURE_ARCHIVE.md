# Trove — Research & Roadmap: authenticated capture + archive

> Planning doc (no code here). Companion to
> [`COMMERCIALIZATION_SPEC.md`](COMMERCIALIZATION_SPEC.md). Captures external
> research on what users want, a design for **authenticated capture of content
> the user has legitimate (often paid) access to**, and **archive-side**
> improvements — plus how each maps to phases/sessions and the licensing system.

## 1. Architecture snapshot (today)

Trove already has **two capture paths** and a growing control plane:

| Path | Code | What it does | Auth today |
|---|---|---|---|
| **Live** | `live_backend/`, `live_recording.py` | Records live cam streams in real time (ffmpeg fleet, HLS) | per-site logic; VPN/proxy plumbing; `secret_store` for API creds |
| **Archive / VOD** | `universal_downloader.py`, `custom_scrapers.py` | Downloads past/archived videos across ~53 sites | `cookies_file` / `cookies_from_browser`, per-scraper `COOKIE_DOMAIN`, `secret_store` |
| **Dashboard** | `webui.py` | Add/remove performers, start/stop, history, **Library tab** (PR #9) | local, 127.0.0.1 |
| **Licensing** | `trove_license/`, `license_service/` (PR #7) | Anonymous account, entitlements, metering | Ed25519 signed requests |

Key existing asset: **cookie/session handling is already real** (see
[`COOKIES_SETUP.md`](../COOKIES_SETUP.md)) — per-site cookie filtering by
`COOKIE_DOMAIN`, browser-cookie import, `secret_store.py` for per-site API
tokens (X bearer/auth_token/ct0, etc.), and an explicit, documented stance of
**not** building DRM circumvention (OnlyFans Widevine etc. are deliberately
out). The work below is mostly **unifying, surfacing in the UI, and
entitlement-gating** what the backend can already do — not inventing capture.

## 2. What users want (research synthesis)

From feature sets of popular recorders/downloaders and archival tools:

- **Auto-record on "went live"** + resume the same file after a crash/restart — the single most-cited feature. ([vodlabs](https://sourceforge.net/projects/vodlabs-recorder/), [Live Recorder](https://addons.mozilla.org/addon/live-recorder/))
- **Broad platform coverage with in-app sign-in** (one tool lists 56 platforms, sign-in on 17). ([vodlabs](https://sourceforge.net/projects/vodlabs-recorder/))
- **Use the viewer's own browser session** to capture what's playing — extensions that detect the active stream in your logged-in session and save MP4. ([Live Stream Downloader](https://www.videohelp.com/software/Live-Stream-Downloader/))
- **Quality selection** and **catch-up-from-start vs from-now** recording modes.
- **Members-only / subscriber capture via cookies** — the common pattern across tools is `--cookies-from-browser` / a `cookies.txt` jar. ([yt-dlp](https://pypi.org/project/yt-dlp/))
- **A real library**: metadata in SQLite, tagging, **dedupe**, search/filter, and a **download-archive** so re-runs skip already-grabbed items. ([xklb](https://pypi.org/project/xklb/), [Tube Archivist](https://github.com/tubearchivist/tubearchivist), [tubeup](https://github.com/exurd/tubeup))
- **Notifications / delivery** when a recording finishes.

## 3. Authenticated capture of paid / private content (the headline ask)

**Goal:** a user who has a *streamer/fan account* and has **paid for private or
subscriber-only** content can load that account into Trove and capture the
content **they already have access to**, across sites, with guided setup.

This is an extension of the existing cookie path — the user's **own
authenticated session** is used to fetch streams their logged-in browser could
already play. It is **not** a paywall bypass and **not** DRM circumvention.

### 3.1 Design — a unified Session/Account manager

- **`trove_auth/` (new package, backend):** one place for per-site *auth
  profiles*, shared by both the live and archive paths.
  - A profile = `{site, label, cookies (jar), headers/tokens, added_at, status}`.
  - **Import** from: the "Get cookies.txt LOCALLY" export, or
    `--cookies-from-browser` (reuse yt-dlp's browser cookie reader), or manual
    token paste (X `auth_token`/`ct0`, Fansly `authorization`, etc.).
  - **Secure storage:** extend `secret_store.py` conventions — encrypted at
    rest (OS keyring or a passphrase), **never** in `config.json` (UI-visible),
    never logged. Cookies grant full account access, so treat as top secrets.
  - **Health/expiry:** detect `cf_clearance`/session expiry and prompt re-import
    (the recorder already surfaces `no cf_clearance cookie — skipping`).
- **"Works for all sites":** two tiers —
  1. **Known sites:** per-site adapter keyed by `COOKIE_DOMAIN` (already the
     pattern) that knows which cookies/tokens matter and the authed endpoints.
  2. **Generic fallback:** a browser-session HLS capture — detect the
     `.m3u8`/MediaSource the logged-in page is already playing and record it
     (what the generic extensions do). Covers long-tail sites without a custom
     adapter. (Uses the existing patchright/browser plumbing.)
- **UI (webui, later phase):** an "Accounts / Sign-ins" panel — add a site, run
  the import wizard, see status (valid / expiring / expired), and a per-capture
  "use account X" selector. Clear copy about what's stored and that it stays
  on-device.
- **Entitlement gating:** authenticated/private capture is a natural **paid
  feature** — gate it through `trove_license.EntitlementManager` (free tier =
  public captures within the 5/24h metering; paid = authenticated profiles +
  unlimited). Plugs into PR #7's API with no server changes.

### 3.2 Hard guardrails (product rules — non-negotiable)

These keep the feature on the defensible side of the spec's §1 posture:

- **No circumvention of DRM or access controls.** If a site uses Widevine/DRM or
  a technical protection measure, Trove does **not** attempt to break it (DMCA
  §1201 exposure exists even without infringement — [17 U.S.C. 1201](https://www.govinfo.gov/link/uscode/17/1201)). Keep OnlyFans-style DRM out, as the codebase already does.
- **Only the user's own, legitimately-obtained session.** No credential sharing,
  no account pools, no reselling access.
- **Consent + personal use.** Private shows are more sensitive than public
  streams; recording a private performance without the performer's consent can
  implicate voyeurism/wiretap and contract terms. Surface an explicit,
  honest consent/ToS warning before enabling private capture.
- **No redistribution features — ever.** No shared library, no upload, no
  cross-user discovery (spec §1.3). Capture is for the user's own device only.
- **Legal review before shipping** (spec §1.4): per-site ToS, jurisdiction,
  and the paid-content terms. This doc is not legal advice.

## 4. Archive-side improvements

Turn the download path + the new Library tab (PR #9) into a real archive:

- **Metadata index (SQLite):** one row per captured file — performer/username,
  site, title, date, duration, size, resolution, source URL hash, tags. Powers
  fast search/filter/sort (pattern: [xklb](https://pypi.org/project/xklb/)).
- **Download-archive / skip-seen:** persist captured source IDs so re-runs don't
  refetch (pattern: [tubeup](https://github.com/exurd/tubeup), yt-dlp
  `--download-archive`). Pairs with the existing `dedupe.py`.
- **Tagging + collections**, saved filters, and a "by performer" folder view.
- **Resumable / integrity:** resume partial VOD downloads; verify with
  `video_repair.py`; quality preference per performer.
- **Scheduling / auto-pull** of new archive items for tracked performers.
- **Export panel** (spec §6.1) for remote-UI users to pull files to their device.
- Reuse the Library tab's **play-in-local-player** + path-confined launch (PR #9).

## 5. Prioritized "next things" (and where they run)

| # | Item | Phase | Session / owner | Notes |
|---|---|---|---|---|
| 1 | Finish licensing (PR #7) + switch tests to `docker compose` once Docker is in | 1 | **this session** | portable PG works now; compose when Docker ready |
| 2 | Merge Library tab (PR #9) | 2 | library session | recordings + "My accounts" from `live_models.json` |
| 3 | `trove_auth/` unified session manager (backend) + secure store | 2–3 | **new session** | builds on `secret_store`/cookies; no DRM |
| 4 | UI "Accounts / Sign-ins" panel + per-capture account selector | 3 | UI session | gate via `EntitlementManager` |
| 5 | Generic browser-session HLS capture (all-sites fallback) | 3 | new session | patchright/MediaSource |
| 6 | Archive metadata DB + dedupe + download-archive + search | 2–3 | new session | extends Library + `dedupe.py` |
| 7 | Auto-record-on-live + crash-resume hardening | 3 | recorder session | most-requested feature |
| 8 | Payments (BTCPay) → entitlement webhook | 3 | new session | slots into `license_service` activate |

> Items 3–8 touch `webui.py`, `live_backend/`, and the scrapers — **off-limits
> to the licensing session**, so they belong to the UI/recorder sessions or new
> dedicated ones, each as its own PR against `upstream-sync-2026-12`.

## 6. Risks & caveats

- **Legal/ethical** (§3.2): private-content capture is more fraught than public;
  consent + personal-use + no-redistribution + no-DRM-circumvention are the line.
- **Maintenance:** authed site adapters break when sites change auth; the generic
  HLS fallback cushions this but is best-effort.
- **Secret handling:** cookie jars are full account access — encrypt at rest,
  never log, never put in `config.json` or screenshots.
- **Enforcement reality** (spec §7): local checks are patchable; real leverage is
  server-side metering + things that need the server. Gate paid capture through
  the signed entitlement + metering, not just a local flag.

## 7. Sources

- [vodlabs recorder](https://sourceforge.net/projects/vodlabs-recorder/) · [Firefox Live Recorder](https://addons.mozilla.org/addon/live-recorder/) · [Live Stream Downloader](https://www.videohelp.com/software/Live-Stream-Downloader/)
- [yt-dlp (cookies-from-browser)](https://pypi.org/project/yt-dlp/) · members-only via cookies ([gist](https://gist.github.com/glubsy/744d3f91b80347b3f684d3dc2fcb12e2))
- [xklb](https://pypi.org/project/xklb/) · [Tube Archivist](https://github.com/tubearchivist/tubearchivist) · [tubeup](https://github.com/exurd/tubeup)
- [17 U.S.C. §1201 (anti-circumvention)](https://www.govinfo.gov/link/uscode/17/1201) · [Stanford: Copyright Protection & Management Systems](https://fairuse.stanford.edu/law/us-code/u-s-copyright-act/copyright-protection-and-management-systems)
