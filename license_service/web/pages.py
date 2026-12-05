"""Server-rendered HTML for the Trove website (account + admin surfaces).

Pages are plain Python strings (no template engine, no asset build) exactly like
the recorder dashboard (``webui.py``), and they link the shared design-system
stylesheet (``/static/trove.css``) so the website and the recorder read as one
product: warm charcoal + gold, flat fills, real web fonts, no gradients, no
middle dots, no em/en dashes.

The account pages do all key handling in the browser (``/static/trove-crypto.js``)
so the seed never reaches the server; the admin pages gate on the admin token.

Imagery is bundled locally under ``static/`` as original duotone SVG line art
(privacy, data, locks, shields, devices) so the page is self-contained and
works offline, with no scraped or third-party copyrighted images. Icons are
inline stroke SVGs (an open Feather/Lucide-style set), never emoji or glyphs.
"""

from __future__ import annotations

import os as _os
from pathlib import Path as _Path

# Keep in lockstep with webui.py's BRAND_* constants so a rename is one edit per
# surface. (We can't import webui here -- importing it would start the recorder.)
BRAND_NAME = "Trove"
BRAND_TAGLINE = "CATCH EVERYTHING"

# ── Distribution / download config (single source of truth) ───────────────────
# The packaged, signed installer is produced by a separate workstream. Until a
# real build exists, DOWNLOAD_URL is empty, and the /download page shows a clean
# "coming soon" state plus run-from-source instructions as the interim path.
#
# To ship a real installer later it is a one-line change: set TROVE_DOWNLOAD_URL
# (and optionally TROVE_APP_VERSION) in the environment, or edit the fallback
# below. Nothing else needs to change. REPO_URL is the public source repo used
# for the run-from-source fallback and is swappable the same way.
DOWNLOAD_URL = _os.environ.get("TROVE_DOWNLOAD_URL", "").strip()
APP_VERSION = _os.environ.get("TROVE_APP_VERSION", "").strip() or "0.1.0-beta"
REPO_URL = _os.environ.get("TROVE_REPO_URL", "").strip() or "https://github.com/KevinStreetCoder/harvestr"

# Cache-busting asset version. Browsers cache /static/* for 5 minutes, so after a
# deploy a stale trove.css / *.js could linger. We stamp every static URL with a
# version derived from the newest static file's mtime (recomputed at import, and
# the server restarts on deploy), so a changed asset always refetches while an
# unchanged one stays cached.
_STATIC = _Path(__file__).resolve().parent / "static"


def _asset_version() -> str:
    try:
        newest = max(p.stat().st_mtime_ns for p in _STATIC.glob("*") if p.is_file())
        return str(newest)[-10:]
    except Exception:
        return "1"


_ASSET_V = _asset_version()


def _sv(path: str) -> str:
    """Append the cache-busting version to a /static asset URL."""
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}v={_ASSET_V}"

# Capture mark: a stream flowing down into a vault/tray (same as webui.py).
_LOGO_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M12 3 L12 13"/><path d="M7.5 9.5 L12 14 L16.5 9.5"/>'
    '<path d="M4 16 Q4 20 8 20 L16 20 Q20 20 20 16"/></svg>'
)
_FAVICON = (
    "data:image/svg+xml;utf8,"
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
    "<rect x='6' y='6' width='52' height='52' rx='14' fill='%23232120'/>"
    "<path d='M32 14 L32 40 M22 32 L32 42 L42 32' stroke='%23e0a33b' stroke-width='3.5' "
    "fill='none' stroke-linecap='round' stroke-linejoin='round'/>"
    "<path d='M18 48 L46 48' stroke='%23e0a33b' stroke-width='3.5' stroke-linecap='round'/></svg>"
)

_THEME_SCRIPT = """
<script>
  // Apply theme, accent pack and language BEFORE first paint (no flash).
  (function () {
    var root = document.documentElement;
    try {
      var t = localStorage.getItem('harvestr-theme');
      if (t !== 'light' && t !== 'dark') t = 'dark';
      root.setAttribute('data-theme', t);
    } catch (_) { root.setAttribute('data-theme', 'dark'); }
    try {
      var p = localStorage.getItem('trove-pack');
      if (p === 'teal' || p === 'rose') root.setAttribute('data-pack', p);
    } catch (_) {}
    try {
      var l = localStorage.getItem('trove-lang');
      if (l) root.setAttribute('lang', l);
    } catch (_) {}
  })();
</script>
"""

# Appearance + language controls (persisted client-side; see trove-i18n.js and
# TroveUI.setPack). Kept compact; they wrap under the nav on narrow screens.
_PREFS = (
    '<div class="hdr-prefs">'
    '<label class="hdr-select-wrap" aria-label="Language">'
    '<span class="hdr-select-ic" aria-hidden="true">'
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/>'
    '<line x1="2" y1="12" x2="22" y2="12"/>'
    '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>'
    '</span>'
    '<select id="lang-select" class="hdr-select" aria-label="Language">'
    '<option value="en">EN</option><option value="es">ES</option></select></label>'
    '<label class="hdr-select-wrap" aria-label="Theme pack">'
    '<span class="hdr-select-ic" aria-hidden="true">'
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round"><circle cx="13.5" cy="6.5" r="2.5"/>'
    '<circle cx="17.5" cy="10.5" r="2.5"/><circle cx="8.5" cy="7.5" r="2.5"/>'
    '<circle cx="6.5" cy="12.5" r="2.5"/>'
    '<path d="M12 2a10 10 0 1 0 0 20 2 2 0 0 0 2-2 2 2 0 0 1 2-2h1a4 4 0 0 0 4-4 10 10 0 0 0-9-10z"/></svg>'
    '</span>'
    '<select id="pack-select" class="hdr-select" aria-label="Theme pack">'
    '<option value="default">Gold</option><option value="teal">Teal</option>'
    '<option value="rose">Rose</option></select></label>'
    '</div>'
)

_FONTS = """
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet"/>
"""

_THEME_TOGGLE = (
    '<button class="theme-toggle" onclick="TroveUI.toggleTheme()" aria-label="Toggle light or dark theme">'
    '<svg class="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="5"/>'
    '<line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/>'
    '<line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/>'
    '<line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/>'
    '<line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>'
    '<svg class="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg></button>'
)

# A signed-in affordance in the header. Hidden by default; TroveUI.reflectAuth()
# reveals it (and swaps "Start free" CTAs to "Open my account") when this device
# holds an account key. Account presence is a local, client-only signal.
_ACCT_CHIP = (
    '<a class="acct-chip hidden" id="acct-chip" href="/account" aria-label="Your account">'
    '<span class="dot"></span><span data-i18n="chip.signedin">Signed in</span></a>'
)

# ── Inline icon set (stroke SVG on currentColor; never emoji/glyphs) ──────────
_ICON_PATHS = {
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "key": '<path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    "server": '<rect x="2" y="3" width="20" height="8" rx="2"/><rect x="2" y="13" width="20" height="8" rx="2"/><line x1="6" y1="7" x2="6.01" y2="7"/><line x1="6" y1="17" x2="6.01" y2="17"/>',
    "coin": '<circle cx="12" cy="12" r="9"/><path d="M14.5 9.2a2.6 2.6 0 0 0-2.5-1.7c-1.4 0-2.5 1-2.5 2.2 0 2.9 5 1.4 5 4.3 0 1.2-1.1 2.2-2.5 2.2a2.6 2.6 0 0 1-2.5-1.7"/><line x1="12" y1="6" x2="12" y2="7.5"/><line x1="12" y1="16.5" x2="12" y2="18"/>',
    "user": '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    "record": '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.5"/>',
    "folder": '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
    "zap": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    "lock": '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "eyeoff": '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/>',
    "arrow": '<line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>',
    "chevron": '<polyline points="6 9 12 15 18 9"/>',
    "copy": '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    "info": '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    "monitor": '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
    "external": '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>',
    "power": '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
}


def _ic(name: str, cls: str = "", sw: str = "2") -> str:
    p = _ICON_PATHS.get(name, "")
    c = ("ic " + cls).strip()
    return (
        f'<svg class="{c}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        f'stroke-width="{sw}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{p}</svg>'
    )


def _nav(active: str) -> str:
    # Public nav only. /admin is operator-only: reachable by direct URL, never
    # advertised here or in the footer.
    items = [("/", "Home", "home"), ("/account", "Account", "account"),
             ("/upgrade", "Pricing", "upgrade")]
    links = "".join(
        f'<a href="{href}" class="{"active" if key == active else ""}" data-i18n="nav.{key}">{label}</a>'
        for href, label, key in items
    )
    # "Download" only shows once this device holds an account key. It is always in
    # the markup (server has no auth signal) and revealed by TroveUI.reflectAuth()
    # toggling body.signed-in; see the `.nav-download` rule in trove.css.
    dl_cls = "nav-download" + (" active" if active == "download" else "")
    download = f'<a href="/download" class="{dl_cls}" data-i18n="nav.download">Download</a>'
    rc_cls = "nav-remote" + (" active" if active == "remote" else "")
    remote = f'<a href="/remote" class="{rc_cls}" data-i18n="nav.remote">Remote</a>'
    return f'<nav class="header-nav">{links}{download}{remote}</nav>'


def _shell(*, title: str, body: str, active: str, scripts: str = "", extra_head: str = "") -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>{title}</title>
<meta name="description" content="{BRAND_NAME} is an anonymous, self-hosted stream recorder. No email, no identity, crypto-only paid tier."/>
<link rel="icon" href="{_FAVICON}"/>
{_FONTS}
<link rel="stylesheet" href="{_sv('/static/trove.css')}"/>
{_THEME_SCRIPT}
{extra_head}
</head>
<body>
<header>
  <a class="brand" href="/">
    <span class="logo" aria-hidden="true">{_LOGO_SVG}</span>
    <div>
      <h1>{BRAND_NAME}</h1>
      <div class="tagline">{BRAND_TAGLINE}</div>
    </div>
  </a>
  <div class="header-spacer"></div>
  {_nav(active)}
  {_ACCT_CHIP}
  {_PREFS}
  {_THEME_TOGGLE}
</header>
{body}
<div id="toast-stack"></div>
<script src="{_sv('/static/trove-ui.js')}"></script>
<script src="{_sv('/static/trove-i18n.js')}"></script>
{scripts}
</body>
</html>"""


# ── Landing / marketing ──────────────────────────────────────────────────────

def _feature(icon: str, title: str, text: str) -> str:
    return f"""<div class="feat-card">
      <span class="feat-ic">{_ic(icon)}</span>
      <h3>{title}</h3>
      <p>{text}</p>
    </div>"""


def _step(num: str, icon: str, title: str, text: str) -> str:
    return f"""<div class="step">
      <div class="step-top"><span class="step-num">{num}</span>{_ic(icon, "step-ic")}</div>
      <h3>{title}</h3>
      <p>{text}</p>
    </div>"""


def _faq(q: str, a: str) -> str:
    return f"""<details class="faq-item">
      <summary>{q}{_ic("chevron", "faq-chev")}</summary>
      <div class="faq-a">{a}</div>
    </details>"""


def landing_page() -> str:
    features = "".join([
        _feature("eyeoff", "Zero personal data",
                 "Your account is a random key pair generated on your device. No email, no phone, nothing that ties a handle to you."),
        _feature("key", "One recovery phrase",
                 "A 24 word phrase is your only key. Keep it safe, we hold nothing to reset it, by design."),
        _feature("download", "Files stay local",
                 "Recordings are written to your own disk. Nothing is uploaded, hosted, indexed, or resold."),
        _feature("server", "Honest metering",
                 "The only thing our server counts is session starts per opaque handle. No model names, no URLs, no media."),
        _feature("shield", "Self-hosted tool",
                 "You run the recorder yourself. We sell the software, never the content, and never a shared library."),
        _feature("coin", "Crypto, non-custodial",
                 "The paid tier is billed in crypto through a self-hosted BTCPay invoice, so paying keeps you anonymous too."),
    ])

    steps = "".join([
        _step("1", "user", "Create an anonymous account",
              "Generate a key pair in your browser and save the recovery phrase. No sign-up form, no inbox."),
        _step("2", "record", "Record the streams you choose",
              "Point the recorder at the public streams you want to keep. The free pass runs 5 sessions every 24 hours."),
        _step("3", "folder", "Keep the files on your disk",
              "Captures land in your own folder. They never touch our servers, so only you ever have them."),
    ])

    anon_points = "".join(
        f'<li>{_ic("check", "li-ic", "2.4")}<span>{t}</span></li>' for t in [
            "On first run the app mints a random Account ID and a local key pair.",
            "We can see usage per handle, never who the handle is.",
            "No email, no phone, no name, nothing a processor or court could subpoena from us.",
            "Lose the recovery phrase and the account is gone, we cannot reset what we never held.",
        ]
    )
    local_points = "".join(
        f'<li>{_ic("check", "li-ic", "2.4")}<span>{t}</span></li>' for t in [
            "Captures are written straight to your own disk, in your own folder.",
            "Our servers only ever handle licensing, account state, and usage counters.",
            "No upload step, no hosting, no discovery of performers by us, ever.",
            "The 1 hour free cap is enforced locally, the session count is the only server-side meter.",
        ]
    )

    faqs = "".join([
        _faq("Is recording streams legal?",
             "Personal, offline recording of a public stream is widely treated as a grey area and rarely pursued. "
             "Reselling or redistributing recordings is the clear violation, so " + BRAND_NAME + " deliberately has no "
             "sharing, no shared library, and no way for us to publish anything. It is a tool you run for your own use."),
        _faq("Can you see my recordings or who I record?",
             "No. The recorder runs on your machine and writes to your disk. Our service stores only an opaque account id, "
             "your license state, and a count of session starts. We never receive model names, URLs, IPs, or media."),
        _faq("How is the account anonymous?",
             "Your account is an Ed25519 key pair created in your browser. The private key never leaves your device, and the "
             "account id is just an opaque handle. There is no email or identity attached to it on our side."),
        _faq("What does the free pass include?",
             "Five recording sessions every rolling 24 hours, each capped at one hour. The session count is metered on our "
             "server so it stays honest, the one hour cap is enforced locally by the recorder."),
        _faq("How will paid plans be billed?",
             "The monthly plan will be paid in crypto via a self-hosted, non-custodial BTCPay invoice, so paying keeps you "
             "anonymous. That checkout is a later phase, nothing is charged today, and your free account keeps working."),
        _faq("What if I lose my recovery phrase?",
             "There is no reset, by design. We hold no identity to verify you against, so anyone with the phrase controls the "
             "account and losing it loses the account. Store it in a password manager or write it down."),
    ])

    body = f"""
<main>
  <section class="hero-wrap">
    <div class="container hero-split">
      <div class="hero-copy">
        <span class="eyebrow">{_ic("lock", "", "2.2")} Anonymous, self-hosted recorder</span>
        <h1>Record live streams. Stay <span class="gold">completely anonymous</span>.</h1>
        <p class="lede">{BRAND_NAME} runs on your machine and records the streams you choose. We never see a
          recording, a model, or a name. Start free, no email, no card.</p>
        <div class="hero-cta">
          <a class="btn primary lg cta-start" href="/account" data-cta-start>Start free {_ic("arrow", "", "2.4")}</a>
          <a class="btn ghost lg" href="/upgrade">See pricing</a>
        </div>
        <div class="hero-note">{_ic("check", "", "2.4")} No email. No card. Runs entirely on your own machine.</div>
      </div>
      <div class="hero-media">
        <img src="/static/art-hero.svg" alt="A recorder window capturing a live stream down into a local vault" width="640" height="480" loading="eager"/>
      </div>
    </div>
  </section>

  <section class="trust-band">
    <div class="container trust-grid">
      <div class="trust-item">{_ic("eyeoff")}<div><strong>0</strong><span>bytes of personal data</span></div></div>
      <div class="trust-item">{_ic("clock")}<div><strong>5 / 24h</strong><span>free sessions, 1h each</span></div></div>
      <div class="trust-item">{_ic("download")}<div><strong>100%</strong><span>files kept on your disk</span></div></div>
      <div class="trust-item">{_ic("coin")}<div><strong>Crypto</strong><span>non-custodial paid tier</span></div></div>
    </div>
  </section>

  <section class="container section">
    <div class="section-head">
      <span class="eyebrow">Why {BRAND_NAME}</span>
      <h2>Privacy is the architecture, not a setting</h2>
      <p>Every design choice points the same way: we sell the tool, we never touch the content, and we keep
        nothing that could identify you.</p>
    </div>
    <div class="feat-grid">{features}</div>
  </section>

  <section class="band">
    <div class="container section">
      <div class="section-head">
        <span class="eyebrow">How it works</span>
        <h2>Three steps, no account form</h2>
        <p>From nothing to recording in under a minute, without handing over a single detail about yourself.</p>
      </div>
      <div class="steps">{steps}</div>
    </div>
  </section>

  <section class="container section">
    <div class="split">
      <div class="split-media">
        <img src="/static/art-anon.svg" alt="An anonymous identity card with every field redacted, next to a recovery key" width="560" height="420" loading="lazy"/>
      </div>
      <div class="split-copy">
        <span class="eyebrow">{_ic("eyeoff", "", "2.2")} Anonymity</span>
        <h2>Anonymous by construction, not by promise</h2>
        <p>There is no account to deanonymize. The private key lives on your device and the only thing we ever
          store against your handle is a session counter.</p>
        <ul class="check-list">{anon_points}</ul>
      </div>
    </div>
  </section>

  <section class="band">
    <div class="container section">
      <div class="split reverse">
        <div class="split-media">
          <img src="/static/art-local.svg" alt="Recordings written to a local drive and folder, with cloud upload crossed out" width="520" height="400" loading="lazy"/>
        </div>
        <div class="split-copy">
          <span class="eyebrow">{_ic("download", "", "2.2")} Local first</span>
          <h2>Your recordings never leave your machine</h2>
          <p>{BRAND_NAME} is the recorder you run yourself. Our servers only ever handle licensing and anonymous
            usage counters, never a single frame of video.</p>
          <ul class="check-list">{local_points}</ul>
        </div>
      </div>
    </div>
  </section>

  <section class="container section">
    <div class="split">
      <div class="split-media">
        <img src="/static/art-crypto.svg" alt="A non-custodial crypto invoice with a coin and shield, marked coming soon" width="520" height="400" loading="lazy"/>
      </div>
      <div class="split-copy">
        <span class="eyebrow">{_ic("coin", "", "2.2")} Pricing</span>
        <h2>Free forever to start, crypto when you grow</h2>
        <p>The free pass is metered and genuinely useful. When you need more, one simple plan removes the caps,
          billed in crypto so it stays anonymous.</p>
        <div class="price-mini">
          <div class="price-mini-card">
            <div class="pm-name">Free pass</div>
            <div class="pm-price">$0</div>
            <div class="pm-sub">5 sessions / 24h, 1h cap</div>
          </div>
          <div class="price-mini-card featured">
            <div class="pm-name">Monthly</div>
            <div class="pm-price">$12 <small>/ month</small></div>
            <div class="pm-sub">Unlimited, crypto checkout coming soon</div>
          </div>
        </div>
        <div class="hero-cta">
          <a class="btn primary" href="/upgrade">See full pricing {_ic("arrow", "", "2.4")}</a>
          <a class="btn ghost cta-start" href="/account" data-cta-start>Start free</a>
        </div>
      </div>
    </div>
  </section>

  <section class="band">
    <div class="container section narrow-section">
      <div class="section-head">
        <span class="eyebrow">FAQ</span>
        <h2>Questions, answered straight</h2>
      </div>
      <div class="faq">{faqs}</div>
    </div>
  </section>

  <section class="container section">
    <div class="cta-band">
      <div>
        <h2>Start recording in under a minute</h2>
        <p>No email, no card, no personal data. Create your anonymous account and keep what you capture.</p>
      </div>
      <a class="btn primary lg cta-start" href="/account" data-cta-start>Start free {_ic("arrow", "", "2.4")}</a>
    </div>
  </section>
</main>
<footer>
  <div class="foot-brand"><span class="logo-sm" aria-hidden="true">{_LOGO_SVG}</span> {BRAND_NAME}</div>
  <p>{BRAND_NAME} is a tool you run yourself. We never host, store, index, or resell recordings.</p>
  <nav class="foot-links">
    <a href="/account">Account</a>
    <a href="/upgrade">Pricing</a>
  </nav>
</footer>
"""
    return _shell(title=f"{BRAND_NAME}, anonymous stream recorder", body=body, active="home")


# ── Account (onboarding + status) ────────────────────────────────────────────

def account_page() -> str:
    body = """
<main class="container narrow" id="account-root">
  <div id="view-loading" class="empty">Loading...</div>

  <!-- NEW ACCOUNT / WELCOME -->
  <section id="view-welcome" class="hidden">
    <h2 class="page-title" data-i18n="acct.welcome.title">Your anonymous account</h2>
    <p class="page-sub">No email, no card. One key pair, generated in your browser. The private key
       never leaves this device.</p>
    <div class="card onboard-primary">
      <div class="onboard-head">
        <span class="onboard-ic"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg></span>
        <div>
          <h2 data-i18n="acct.create.title">Create a new account</h2>
          <p class="sub">We generate a key pair locally and show you a 24 word recovery phrase once.
             That phrase is the only way back in.</p>
        </div>
      </div>
      <label class="field" style="margin-top:14px"><span data-i18n="acct.referral.field">Referral code (optional)</span>
        <input id="referral-code-input" type="text" placeholder="e.g. RSU9M3DH48" spellcheck="false"
               autocomplete="off" maxlength="24" style="text-transform:uppercase"/>
      </label>
      <p class="sub" style="margin:-6px 0 0">Have a friend's code? Enter it to start with bonus free sessions. No code needed to sign up.</p>
      <button class="primary lg block" id="btn-create" style="margin-top:14px" data-i18n="acct.create.btn">Create my anonymous account</button>
    </div>
    <div class="card">
      <h2 data-i18n="acct.recover.title">Recover an existing account</h2>
      <p class="sub">Paste your 24 word recovery phrase to load your account on this device.</p>
      <label class="field"><span>Recovery phrase</span>
        <textarea id="recover-phrase" placeholder="word1 word2 word3 ..." spellcheck="false"></textarea>
      </label>
      <button class="ghost block" id="btn-recover" data-i18n="acct.recover.btn">Recover account</button>
    </div>
  </section>

  <!-- UNLOCK (when a 2nd factor is set on this device) -->
  <section id="view-unlock" class="hidden">
    <h2 class="page-title">Unlock your account</h2>
    <p class="page-sub">This device has a second factor set. Unlock locally, nothing is sent anywhere.</p>
    <div class="card">
      <label class="field" id="unlock-pass-field"><span>Passphrase</span>
        <input id="unlock-pass" type="password" autocomplete="current-password" spellcheck="false"/>
      </label>
      <label class="field" id="unlock-totp-field" style="display:none"><span>Sign-in code</span>
        <input id="unlock-totp" type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="123456"/>
      </label>
      <p class="field-err" id="unlock-err" style="display:none"></p>
      <button class="primary block" id="btn-unlock">Unlock</button>
      <button class="ghost block" id="btn-unlock-signout" style="margin-top:10px">Use a different account</button>
    </div>
  </section>

  <!-- PHRASE REVEAL (once) -->
  <section id="view-phrase" class="hidden">
    <h2 class="page-title">Save your recovery phrase</h2>
    <p class="page-sub">This is the only time we show it. Write it down or store it in a password
       manager. Anyone with this phrase controls the account; losing it loses the account.</p>
    <div class="card">
      <div class="callout warn" style="margin-bottom:14px">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
        <div>We cannot recover this for you. There is no email reset, by design.</div>
      </div>
      <div class="phrase-grid" id="phrase-grid"></div>
      <div class="row between" style="margin-top:14px">
        <button class="ghost" id="btn-copy-phrase">
          <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
          Copy phrase
        </button>
        <label class="checkbox">
          <input type="checkbox" id="phrase-ack"/>
          <span>I have saved it</span>
        </label>
      </div>
    </div>
    <button class="primary block lg" id="btn-phrase-done" disabled>Continue to my account</button>
  </section>

  <!-- STATUS -->
  <section id="view-status" class="hidden">
    <div class="row between" style="margin-bottom:6px">
      <h2 class="page-title" style="margin:0" data-i18n="acct.status.title">Account status</h2>
      <button class="ghost xs" id="btn-signout" data-i18n="acct.signout">Sign out</button>
    </div>
    <p class="page-sub">This device holds your key. These numbers come straight from the metering
       service.</p>

    <div class="card">
      <div class="row between">
        <div>
          <div class="muted" style="font-size:11px;text-transform:uppercase;letter-spacing:.6px">Account id</div>
          <div class="mono" id="st-account-id" style="font-size:14px;margin-top:3px"></div>
        </div>
        <span class="pill" id="st-tier-pill"></span>
      </div>
    </div>

    <a class="card dl-cta" href="/download">
      <span class="dl-cta-ic">""" + _ic("download") + """</span>
      <span class="dl-cta-text">
        <strong data-i18n="acct.getapp.title">Get the Trove app</strong>
        <span>Download the recorder and run it on your machine. Your anonymous license activates it.</span>
      </span>
      <span class="dl-cta-arrow">""" + _ic("arrow", "", "2.4") + """</span>
    </a>

    <div class="card" id="card-free">
      <h2>Free pass usage</h2>
      <p class="sub">5 sessions per rolling 24 hours, each capped at 1 hour.</p>
      <div class="meter" id="st-meter"></div>
      <div class="row between" style="font-size:13px;margin-top:8px">
        <span id="st-remaining" class="muted"></span>
        <span id="st-reset" class="muted"></span>
      </div>
    </div>

    <div class="card">
      <div class="kv"><span class="k">Tier</span><span class="v" id="st-tier"></span></div>
      <div class="kv"><span class="k">Session cap</span><span class="v" id="st-cap"></span></div>
      <div class="kv" id="kv-expiry" style="display:none"><span class="k">Subscription until</span><span class="v" id="st-expiry"></span></div>
      <div class="kv"><span class="k">Last seen by service</span><span class="v" id="st-lastseen"></span></div>
    </div>

    <div class="card" id="card-devices" style="display:none">
      <div class="row between" style="margin-bottom:4px">
        <h2 style="margin:0" data-i18n="acct.devices.title">Devices</h2>
        <span class="pill" id="dev-count"></span>
      </div>
      <p class="sub">Your paid plan runs the recorder on up to <span id="dev-max">2</span> machines at once. Deactivate one to free a slot for another.</p>
      <div id="dev-list" class="dev-list"></div>
    </div>

    <div class="card" id="card-referral" style="display:none">
      <h2 data-i18n="acct.referral.title">Invite a friend</h2>
      <p class="sub">Share your code. When a new account redeems it at signup, you both get <span id="ref-bonus">3</span> bonus free sessions. This is an account code only, it never shares any recordings or activity.</p>
      <div class="ref-row">
        <code class="ref-code mono" id="ref-code">----------</code>
        <button class="ghost xs" id="btn-copy-ref">""" + _ic("copy") + """<span>Copy</span></button>
      </div>
      <p class="ref-stat" id="ref-stat"></p>
    </div>

    <div class="card" id="card-2fa">
      <h2>Security</h2>
      <p class="sub">Optional, anonymous, on this device only. No email, phone or SMS, ever. These protect the key stored in this browser.</p>
      <div class="kv"><span class="k">Key encryption</span><span class="v"><span class="pill" id="sec-enc-pill"></span></span></div>
      <div class="row" id="sec-enc-actions" style="margin-top:8px"></div>
      <div id="sec-pass-panel" class="sec-panel" style="display:none">
        <label class="field"><span id="sec-pass-label">New passphrase</span>
          <input id="sec-pass1" type="password" autocomplete="new-password" spellcheck="false"/></label>
        <label class="field"><span>Confirm passphrase</span>
          <input id="sec-pass2" type="password" autocomplete="new-password" spellcheck="false"/></label>
        <p class="sub" style="margin:0 0 10px">If you lose this passphrase, only your 24-word recovery phrase can restore the account. There is no reset, by design.</p>
        <div class="row"><button class="ghost" id="sec-pass-cancel">Cancel</button><button class="primary" id="sec-pass-save">Save passphrase</button></div>
      </div>
      <hr class="sec-hr"/>
      <div class="kv"><span class="k">Sign-in code (TOTP)</span><span class="v"><span class="pill" id="sec-totp-pill"></span></span></div>
      <div class="row" id="sec-totp-actions" style="margin-top:8px"></div>
      <div id="sec-totp-panel" class="sec-panel" style="display:none">
        <p class="sub" style="margin-top:0">Add this key to an authenticator app (Aegis, 1Password, Google Authenticator), then enter the current code to confirm. Generated and checked only on this device.</p>
        <div class="ref-row"><code class="ref-code mono" id="sec-totp-secret" style="font-size:13px;letter-spacing:1px"></code><button class="ghost xs" id="sec-totp-copy">""" + _ic("copy") + """<span>Copy</span></button></div>
        <p class="sub" style="margin:8px 0 10px">Or open: <a id="sec-totp-uri" href="#" class="mono" style="word-break:break-all;font-size:11.5px"></a></p>
        <label class="field"><span>Current 6-digit code</span>
          <input id="sec-totp-code" type="text" inputmode="numeric" maxlength="6" placeholder="123456"/></label>
        <div class="row"><button class="ghost" id="sec-totp-cancel">Cancel</button><button class="primary" id="sec-totp-enable">Enable sign-in code</button></div>
      </div>
    </div>

    <div class="row">
      <button class="ghost" id="btn-refresh" data-i18n="acct.refresh">Refresh</button>
      <a class="btn primary" id="btn-upgrade" href="/upgrade" style="margin-left:auto" data-i18n="acct.upgrade">Upgrade</a>
    </div>
  </section>
</main>
"""
    scripts = (
        f'<script src="{_sv("/static/tweetnacl.min.js")}"></script>'
        f'<script src="{_sv("/static/trove-crypto.js")}"></script>'
        f'<script src="{_sv("/static/trove-account.js")}"></script>'
    )
    return _shell(title=f"{BRAND_NAME} account", body=body, active="account", scripts=scripts)


# ── Upgrade / pricing ────────────────────────────────────────────────────────

def upgrade_page() -> str:
    # Exact supporting copy required by the product brief. Kept verbatim here and
    # mirrored in the modal (trove-upgrade.js) so it is impossible to drift.
    monthly_copy = (
        "The monthly plan ($12 / month) will be paid in crypto via a self-hosted, non-custodial "
        "BTCPay invoice. That checkout is a later phase, so nothing is charged today. Your free "
        "account keeps working in the meantime."
    )
    check = _ic("check", "", "2.4")
    body = f"""
<main class="container">
  <div class="section-head" style="text-align:center;margin-top:8px">
    <span class="eyebrow">Pricing</span>
    <h2 class="page-title" style="margin:0 0 6px">Simple, anonymous pricing</h2>
    <p class="page-sub" style="margin:0 auto;max-width:560px">The free pass is metered. One plan removes the caps,
       billed in crypto so it stays anonymous.</p>
  </div>

  <div class="grid cols-2 pricing-grid">
    <div class="card plan">
      <h2>Free pass</h2>
      <div class="price">$0</div>
      <p class="plan-sub">Everything you need to try {BRAND_NAME}, with no card and no email.</p>
      <ul>
        <li>{check}5 recording sessions / 24h</li>
        <li>{check}1 hour cap per session</li>
        <li>{check}No email, no card, no personal data</li>
        <li>{check}Files stay on your own disk</li>
      </ul>
      <a class="btn ghost block cta-start" href="/account" data-cta-start>Start free</a>
    </div>

    <div class="card plan featured">
      <span class="ribbon">Coming soon</span>
      <h2>Monthly</h2>
      <div class="price">$12 <small>/ month</small></div>
      <p class="plan-sub">Unlimited recording, no session count, no 1 hour cap.</p>
      <ul>
        <li>{check}Unlimited recording sessions</li>
        <li>{check}No 1 hour cap per session</li>
        <li>{check}Crypto, self-hosted and non-custodial</li>
        <li>{check}Cancel any time, nothing auto-charges</li>
      </ul>
      <button class="primary block" id="btn-subscribe" data-plan="monthly" disabled aria-disabled="true">Crypto checkout coming soon</button>
      <p class="plan-foot" id="subscribe-foot">{_ic("clock", "", "2.2")} Payments are not live yet.</p>
    </div>
  </div>

  <div class="card coming-soon-note" style="margin-top:22px">
    <div class="callout info">
      <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
      <div>{monthly_copy}</div>
    </div>
  </div>

  <div class="section-head" style="text-align:center;margin-top:34px">
    <span class="eyebrow">Good to know</span>
    <h2>What a subscription changes</h2>
  </div>
  <div class="grid cols-3">
    <div class="feat-card">
      <span class="feat-ic">{_ic("zap")}</span>
      <h3>Caps removed</h3>
      <p>No more 5 sessions per 24 hours and no 1 hour cap. Record as much as you want.</p>
    </div>
    <div class="feat-card">
      <span class="feat-ic">{_ic("eyeoff")}</span>
      <h3>Still anonymous</h3>
      <p>Crypto billing means paying never attaches a name to your account on our side.</p>
    </div>
    <div class="feat-card">
      <span class="feat-ic">{_ic("lock")}</span>
      <h3>Non-custodial</h3>
      <p>A self-hosted BTCPay invoice means we never hold funds and never run custody.</p>
    </div>
  </div>
</main>

<div class="modal-backdrop" id="stub-modal">
  <div class="modal-card">
    <div class="head">
      <span class="ic-wrap"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg></span>
      <h3 id="stub-title">Crypto checkout coming soon</h3>
      <button class="xs ghost" onclick="document.getElementById('stub-modal').classList.remove('show')" aria-label="Close">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <p style="color:var(--text-2);font-size:13.5px;margin:0 0 16px" id="stub-body"></p>
    <button class="primary block" onclick="document.getElementById('stub-modal').classList.remove('show')">Got it</button>
  </div>
</div>

<!-- Crypto checkout modal (shown only when live payments are enabled). The
     whole flow is account-tied and signed; in mock mode a local "simulate
     payment" fires the signed webhook so the path is testable with no funds. -->
<div class="modal-backdrop" id="checkout-modal">
  <div class="modal-card">
    <div class="head">
      <span class="ic-wrap">{_ic("coin")}</span>
      <h3 id="checkout-title">Crypto checkout</h3>
      <button class="xs ghost" onclick="document.getElementById('checkout-modal').classList.remove('show')" aria-label="Close">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <div id="checkout-body">
      <p style="color:var(--text-2);font-size:13.5px;margin:0 0 14px" id="checkout-desc">
        Your anonymous license, upgraded. Pay the invoice below in crypto to unlock unlimited recording.
      </p>
      <div class="card" style="background:var(--bg);margin:0 0 14px">
        <div class="row between"><span class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.6px">Plan</span><span id="checkout-plan" class="mono">Monthly</span></div>
        <div class="row between" style="margin-top:8px"><span class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.6px">Amount</span><span id="checkout-amount" class="mono"></span></div>
        <div class="row between" style="margin-top:8px"><span class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.6px">Invoice</span><span id="checkout-invoice" class="mono" style="font-size:11.5px"></span></div>
      </div>
      <div class="callout info" id="checkout-note" style="margin:0 0 14px">
        {_ic("info")}
        <div id="checkout-note-text">A self-hosted, non-custodial BTCPay invoice. We never hold funds or see who you are.</div>
      </div>
      <a class="btn ghost block" id="checkout-open" href="#" target="_blank" rel="noopener" style="display:none;margin-bottom:10px">{_ic("external")} Open crypto checkout</a>
      <button class="primary block" id="checkout-mock-pay" style="display:none">{_ic("check")} Simulate payment (mock)</button>
      <div id="checkout-status" style="margin-top:12px"></div>
    </div>
  </div>
</div>
"""
    scripts = (
        f'<script src="{_sv("/static/tweetnacl.min.js")}"></script>'
        f'<script src="{_sv("/static/trove-crypto.js")}"></script>'
        f'<script src="{_sv("/static/trove-upgrade.js")}"></script>'
    )
    return _shell(title=f"{BRAND_NAME} pricing", body=body, active="upgrade", scripts=scripts)


# ── Download / get the app ────────────────────────────────────────────────────

def download_page() -> str:
    # The download control has two states, driven entirely by DOWNLOAD_URL:
    #   * empty  -> a packaged build is not published yet: a disabled "coming
    #               soon" button + run-from-source fallback below.
    #   * set    -> a real, direct download link (versioned) goes live with no
    #               other change.
    if DOWNLOAD_URL:
        download_control = (
            f'<a class="btn primary block lg" href="{DOWNLOAD_URL}" download rel="nofollow">'
            f'{_ic("download", "", "2.4")} Download {BRAND_NAME} {APP_VERSION}</a>'
            f'<p class="plan-foot">{_ic("shield", "", "2.2")} Signed Windows build. Runs entirely on your machine.</p>'
        )
    else:
        download_control = (
            '<button class="primary block lg" disabled aria-disabled="true">'
            f'{_ic("download", "", "2.4")} Packaged installer, coming soon</button>'
            f'<p class="plan-foot">{_ic("clock", "", "2.2")} A signed Windows build is being packaged now. '
            'Use the run from source steps below in the meantime.</p>'
        )

    steps = "".join([
        _step("1", "download", "Get the app",
              "Download the packaged " + BRAND_NAME + " build, or clone the source. One tool, no setup form, nothing to sign up for again."),
        _step("2", "server", "Run it on your machine",
              "Launch " + BRAND_NAME + " locally. It opens its dashboard in your browser, exactly like the self-hosted recorder it is. Recordings write straight to your own disk."),
        _step("3", "key", "Your license activates it",
              "Sign in with your recovery phrase. Your anonymous license unlocks the recorder, and the private key never leaves your device."),
    ])

    src_caption = (
        "Have Python installed? You can run " + BRAND_NAME + " from source today. Clone the public "
        "repository and launch the local dashboard. The same anonymous account signs you in."
    )

    body = f"""
<main class="container narrow">
  <div class="section-head" style="margin-bottom:22px">
    <span class="eyebrow">{_ic("download", "", "2.2")} Get the app</span>
    <h2 class="page-title" style="margin:0 0 6px">Download {BRAND_NAME}, run it yourself</h2>
    <p class="page-sub" style="margin:0">{BRAND_NAME} is a tool you run on your own machine. You download it,
       launch it locally, and your anonymous license activates it. We never host, store, or see a single recording.</p>
  </div>

  <!-- Signed-in account band (revealed by trove-download.js) -->
  <a class="card dl-acct hidden" id="dl-acct" href="/account">
    <span class="dl-acct-ic">{_ic("user")}</span>
    <span class="dl-acct-text">
      <span class="dl-acct-label">This download is tied to your account</span>
      <span class="dl-acct-id mono" id="dl-acct-id"></span>
    </span>
    <span class="pill free" id="dl-tier-pill"><span class="dot"></span>Free pass</span>
  </a>

  <!-- Not signed in yet -->
  <div class="card callout info dl-signin hidden" id="dl-signin">
    {_ic("info")}
    <div>You can download {BRAND_NAME} without an account, but your anonymous license is what unlocks it.
      <a href="/account" class="gold">Create your free account</a> first, it takes under a minute.</div>
  </div>

  <!-- Local-origin bridge: hand off to a recorder already running on this machine. -->
  <div class="card dl-recorder">
    <span class="dl-recorder-ic">{_ic("monitor")}</span>
    <div class="dl-recorder-text">
      <span class="dl-recorder-label">Already running {BRAND_NAME}?</span>
      <h2 style="margin:2px 0 0">Open your recorder</h2>
      <p class="sub" style="margin:5px 0 0">Your anonymous license unlocks the local recorder on this machine.
        Jump straight to its live dashboard, no second sign in.</p>
    </div>
    <a class="btn primary" href="http://127.0.0.1:7860/#live">
      {_ic("external", "", "2.2")} Open recorder
    </a>
  </div>

  <div class="card dl-download">
    <div class="dl-download-head">
      <span class="dl-badge">{_ic("record")}</span>
      <div>
        <h2 style="margin:0">{BRAND_NAME} for Windows</h2>
        <p class="sub" style="margin:4px 0 0">Self-contained build. Bundles the recorder and its tooling, launches the
           local dashboard in your browser.</p>
      </div>
    </div>
    {download_control}
  </div>

  <div class="section-head" style="margin:38px 0 22px">
    <span class="eyebrow">How activation works</span>
    <h2 style="font-size:clamp(22px,3vw,28px);margin:0 0 10px">Download, run, unlock</h2>
    <p style="color:var(--text-2);font-size:var(--fs-lg);margin:0">Three steps, all on your machine. Nothing about you
       leaves it.</p>
  </div>
  <div class="steps">{steps}</div>

  <div class="card" style="margin-top:28px">
    <div class="dl-download-head" style="margin-bottom:12px">
      <span class="dl-badge"><span class="dl-badge-tint">{_ic("folder")}</span></span>
      <div>
        <h2 style="margin:0">Run from source</h2>
        <p class="sub" style="margin:4px 0 0">{src_caption}</p>
      </div>
    </div>
    <div class="row between" style="margin-bottom:8px">
      <span class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.6px">Terminal</span>
      <button class="ghost xs" onclick="TroveUI.copyText(document.getElementById('dl-src-cmds').textContent.trim())">
        {_ic("copy", "", "2")} Copy
      </button>
    </div>
    <pre class="code-block" id="dl-src-cmds">git clone {REPO_URL}.git
cd harvestr
start-harvestr.bat</pre>
    <div class="callout info" style="margin-top:14px">
      {_ic("lock")}
      <div>Running from source is the same anonymous, local-only tool. Your key stays on your device and nothing is
        uploaded. The packaged installer just saves you the setup.</div>
    </div>
  </div>

  <div class="cta-band" style="margin-top:34px">
    <div>
      <h2>Not set up yet?</h2>
      <p>Create your anonymous account first, then come back here to grab the app.</p>
    </div>
    <a class="btn primary lg cta-start" href="/account" data-cta-start>Create free account {_ic("arrow", "", "2.4")}</a>
  </div>
</main>
"""
    scripts = (
        f'<script src="{_sv("/static/tweetnacl.min.js")}"></script>'
        f'<script src="{_sv("/static/trove-crypto.js")}"></script>'
        f'<script src="{_sv("/static/trove-download.js")}"></script>'
    )
    return _shell(title=f"Get the {BRAND_NAME} app", body=body, active="download", scripts=scripts)


# ── Remote control (dashboard <-> local agent bridge) ──────────────────────────

def remote_page() -> str:
    body = """
<main class="container narrow" id="remote-root">
  <h1 class="page-title">Remote control</h1>
  <p class="page-sub">Drive the Trove recorder on your own machine from here. Control and status only,
     over a direct local connection, your recordings never leave your device.</p>

  <section id="rc-connect">
    <div class="card">
      <h2>Pair with your recorder</h2>
      <p class="sub">On the recorder, open <strong>My account</strong>, then <strong>Remote access</strong>,
         and choose <strong>Pair a dashboard</strong>. Enter its address and the one-time code it shows.</p>
      <label class="field"><span>Local agent address</span>
        <input id="rc-agent" type="text" value="http://127.0.0.1:7860" spellcheck="false"/></label>
      <label class="field"><span>Pairing code</span>
        <input id="rc-code" type="text" inputmode="numeric" placeholder="123-456" autocomplete="off"/></label>
      <p class="field-err" id="rc-err" style="display:none"></p>
      <button class="primary block" id="rc-pair">Pair</button>
    </div>
  </section>

  <section id="rc-dash" class="hidden">
    <div class="card">
      <div class="row between"><h2 style="margin:0">Your recorder</h2>
        <button class="ghost xs" id="rc-unpair">Disconnect</button></div>
      <div class="kv"><span class="k">Agent</span><span class="v mono" id="rc-agent-shown"></span></div>
      <div class="kv"><span class="k">Account</span><span class="v" id="rc-account"></span></div>
      <div class="kv"><span class="k">Recording now</span><span class="v" id="rc-recording"></span></div>
    </div>
    <div class="card">
      <h2>Track a model</h2>
      <div class="rc-add-row">
        <input id="rc-user" type="text" placeholder="username" spellcheck="false"/>
        <select id="rc-site"></select>
        <button class="primary" id="rc-add">Track</button>
      </div>
    </div>
    <div class="card">
      <div class="row between" style="margin-bottom:6px"><h2 style="margin:0">Models</h2>
        <button class="ghost xs" id="rc-refresh">Refresh</button></div>
      <div id="rc-models" class="dev-list"></div>
    </div>
  </section>
</main>
"""
    scripts = f'<script src="{_sv("/static/trove-remote.js")}"></script>'
    return _shell(title=f"{BRAND_NAME} remote", body=body, active="remote", scripts=scripts)


# ── Admin console ─────────────────────────────────────────────────────────────

def admin_page() -> str:
    body = """
<main class="container wide" id="admin-root">
  <!-- LOGIN -->
  <section id="admin-login" class="container narrow hidden" style="padding-top:8px">
    <h2 class="page-title">Operator console</h2>
    <p class="page-sub">Enter the admin token. It is a shared operator secret, separate from any
       account. You see opaque account ids and usage only, never identities.</p>
    <div class="card">
      <label class="field"><span>Admin token</span>
        <input type="password" id="admin-token" placeholder="TROVE_ADMIN_TOKEN" autocomplete="off"/>
      </label>
      <button class="primary block" id="btn-admin-login">Sign in</button>
    </div>
  </section>

  <!-- CONSOLE -->
  <section id="admin-console" class="hidden">
    <div class="row between" style="margin-bottom:16px">
      <div>
        <h2 class="page-title" style="margin:0">Operator console</h2>
        <p class="muted" style="margin:2px 0 0;font-size:12.5px">Opaque account ids and usage only. No identities are stored.</p>
      </div>
      <button class="ghost xs" id="btn-admin-logout">Sign out</button>
    </div>

    <div class="grid cols-4" id="stat-grid" style="margin-bottom:18px"></div>

    <div class="grid cols-2">
      <div class="card">
        <h2>Session starts, last 24h</h2>
        <div class="bars" id="activity-bars"></div>
        <div class="row between" style="margin-top:8px"><span class="muted" style="font-size:11px">24h ago</span><span class="muted" style="font-size:11px">now</span></div>
      </div>
      <div class="card">
        <h2>Subscriptions</h2>
        <div id="sub-breakdown" class="stack" style="gap:10px"></div>
      </div>
    </div>

    <div class="card">
      <h2>Accounts</h2>
      <div class="row" style="margin-bottom:12px">
        <div style="flex:1;min-width:180px"><input type="search" id="acct-search" placeholder="Filter by account id prefix (hex)"/></div>
        <button class="ghost" id="btn-acct-search">Search</button>
        <button class="ghost" id="btn-acct-refresh">Refresh</button>
      </div>
      <div class="scroll-x">
        <table>
          <thead><tr><th>Account id</th><th>Tier</th><th>Used / limit (24h)</th><th>Total sessions</th><th>Last seen</th><th></th></tr></thead>
          <tbody id="acct-rows"></tbody>
        </table>
      </div>
      <div id="acct-empty" class="empty hidden">No accounts match.</div>
      <div class="row end" style="margin-top:12px">
        <button class="ghost xs" id="btn-acct-prev">Prev</button>
        <span class="muted" id="acct-page" style="font-size:12px"></span>
        <button class="ghost xs" id="btn-acct-next">Next</button>
      </div>
    </div>
  </section>
</main>

<!-- ACCOUNT DETAIL / MANAGE -->
<div class="modal-backdrop" id="detail-modal">
  <div class="modal-card" style="max-width:600px">
    <div class="head">
      <span class="ic-wrap"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg></span>
      <h3>Manage account</h3>
      <button class="xs ghost" id="btn-detail-close" aria-label="Close">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <div id="detail-body"></div>
  </div>
</div>
"""
    scripts = f'<script src="{_sv("/static/trove-admin.js")}"></script>'
    return _shell(title=f"{BRAND_NAME} operator console", body=body, active="admin", scripts=scripts)
