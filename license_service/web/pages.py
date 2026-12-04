"""Server-rendered HTML for the Trove website (account + admin surfaces).

Pages are plain Python strings (no template engine, no asset build) exactly like
the recorder dashboard (``webui.py``), and they link the shared design-system
stylesheet (``/static/trove.css``) so the website and the recorder read as one
product: warm charcoal + gold, flat fills, real web fonts, no gradients, no
middle dots, no em/en dashes.

The account pages do all key handling in the browser (``/static/trove-crypto.js``)
so the seed never reaches the server; the admin pages gate on the admin token.
"""

from __future__ import annotations

# Keep in lockstep with webui.py's BRAND_* constants so a rename is one edit per
# surface. (We can't import webui here -- importing it would start the recorder.)
BRAND_NAME = "Trove"
BRAND_TAGLINE = "CATCH EVERYTHING"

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
  (function () {
    try {
      var t = localStorage.getItem('harvestr-theme');
      if (t !== 'light' && t !== 'dark') t = 'dark';
      document.documentElement.setAttribute('data-theme', t);
    } catch (_) { document.documentElement.setAttribute('data-theme', 'dark'); }
  })();
</script>
"""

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


def _nav(active: str) -> str:
    items = [("/", "Home", "home"), ("/account", "Account", "account"),
             ("/upgrade", "Pricing", "upgrade"), ("/admin", "Admin", "admin")]
    links = "".join(
        f'<a href="{href}" class="{"active" if key == active else ""}">{label}</a>'
        for href, label, key in items
    )
    return f'<nav class="header-nav">{links}</nav>'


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
<link rel="stylesheet" href="/static/trove.css"/>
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
  {_THEME_TOGGLE}
</header>
{body}
<div id="toast-stack"></div>
<script src="/static/trove-ui.js"></script>
{scripts}
</body>
</html>"""


# ── Landing / onboarding ────────────────────────────────────────────────────

def landing_page() -> str:
    body = f"""
<main class="container">
  <section class="hero">
    <h1>Record streams. Stay <span class="gold">anonymous</span>.</h1>
    <p>{BRAND_NAME} runs on your machine and records the streams you choose. We never see a
       recording, a model, or a name. Start free, no email, no card.</p>
    <div class="cta">
      <a class="btn primary lg" href="/account" id="cta-start">Start free</a>
      <a class="btn ghost lg" href="/upgrade">See pricing</a>
    </div>
  </section>

  <section class="grid cols-3" aria-label="How it stays private">
    <div class="card feature">
      <svg class="feature-ic ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
      <h3>Zero personal data</h3>
      <p>Your account is a random key pair. No email, no phone, nothing that ties a handle to you.</p>
    </div>
    <div class="card feature">
      <svg class="feature-ic ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/></svg>
      <h3>One recovery phrase</h3>
      <p>A 24 word phrase is your only key. Keep it safe; we hold nothing to reset it for you.</p>
    </div>
    <div class="card feature">
      <svg class="feature-ic ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
      <h3>Files stay local</h3>
      <p>Recordings are written to your own disk. Nothing is uploaded, hosted, indexed, or resold.</p>
    </div>
  </section>

  <section class="card" style="margin-top:22px">
    <h2>What the free pass gives you</h2>
    <div class="grid cols-2">
      <div class="callout info">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
        <div><strong>5 recording sessions</strong> every rolling 24 hours, each capped at <strong>1 hour</strong>. The counter is on our server so it is honest; everything else is local.</div>
      </div>
      <div class="callout teal">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
        <div><strong>Go unlimited</strong> with a subscription, paid in crypto so it stays anonymous. Removes the session count and the 1 hour cap.</div>
      </div>
    </div>
  </section>
</main>
<footer>{BRAND_NAME} is a tool you run yourself. We never host, store, index, or resell recordings. <a href="/admin">Operator console</a></footer>
"""
    return _shell(title=f"{BRAND_NAME}, anonymous stream recorder", body=body, active="home")


# ── Account (onboarding + status) ────────────────────────────────────────────

def account_page() -> str:
    body = """
<main class="container narrow" id="account-root">
  <div id="view-loading" class="empty">Loading...</div>

  <!-- NEW ACCOUNT / WELCOME -->
  <section id="view-welcome" class="hidden">
    <h2 class="page-title">Your anonymous account</h2>
    <p class="page-sub">No email, no card. One key pair, generated in your browser. The private key
       never leaves this device.</p>
    <div class="card">
      <h2>Create a new account</h2>
      <p class="sub">We generate a key pair locally and show you a 24 word recovery phrase once.
         That phrase is the only way back in.</p>
      <button class="primary lg" id="btn-create">Create account</button>
    </div>
    <div class="card">
      <h2>Recover an existing account</h2>
      <p class="sub">Paste your 24 word recovery phrase to load your account on this device.</p>
      <label class="field"><span>Recovery phrase</span>
        <textarea id="recover-phrase" placeholder="word1 word2 word3 ..." spellcheck="false"></textarea>
      </label>
      <button class="ghost" id="btn-recover">Recover account</button>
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
      <div class="row">
        <button class="ghost" id="btn-copy-phrase">Copy phrase</button>
        <label class="row gap-sm" style="margin-left:auto;font-size:13px;color:var(--text-2)">
          <input type="checkbox" id="phrase-ack" style="width:auto"/> I have saved it
        </label>
      </div>
    </div>
    <button class="primary block lg" id="btn-phrase-done" disabled>Continue to my account</button>
  </section>

  <!-- STATUS -->
  <section id="view-status" class="hidden">
    <div class="row between" style="margin-bottom:6px">
      <h2 class="page-title" style="margin:0">Account status</h2>
      <button class="ghost xs" id="btn-signout">Sign out</button>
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

    <div class="row">
      <button class="ghost" id="btn-refresh">Refresh</button>
      <a class="btn primary" id="btn-upgrade" href="/upgrade" style="margin-left:auto">Upgrade</a>
    </div>
  </section>
</main>
"""
    scripts = (
        '<script src="/static/tweetnacl.min.js"></script>'
        '<script src="/static/trove-crypto.js"></script>'
        '<script src="/static/trove-account.js"></script>'
    )
    return _shell(title=f"{BRAND_NAME} account", body=body, active="account", scripts=scripts)


# ── Upgrade / pricing ────────────────────────────────────────────────────────

def upgrade_page() -> str:
    body = f"""
<main class="container">
  <h2 class="page-title">Pricing</h2>
  <p class="page-sub">The free pass is metered. A subscription removes the caps. Paid plans are
     billed in crypto so they stay anonymous.</p>

  <div class="grid cols-3">
    <div class="card plan">
      <h2>Free pass</h2>
      <div class="price">$0</div>
      <ul>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>5 recording sessions / 24h</li>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>1 hour cap per session</li>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>No email, no card</li>
      </ul>
      <a class="btn ghost block" href="/account">Start free</a>
    </div>

    <div class="card plan featured">
      <span class="ribbon">Best value</span>
      <h2>Monthly</h2>
      <div class="price">$12 <small>/ month</small></div>
      <ul>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>Unlimited sessions</li>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>No 1 hour cap</li>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>Crypto, non custodial</li>
      </ul>
      <button class="primary block" data-plan="monthly">Upgrade with crypto</button>
    </div>

    <div class="card plan">
      <h2>Yearly</h2>
      <div class="price">$108 <small>/ year</small></div>
      <ul>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>Everything in Monthly</li>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>Two months free</li>
        <li><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>One renewal a year</li>
      </ul>
      <button class="primary block" data-plan="yearly">Upgrade with crypto</button>
    </div>
  </div>

  <div class="card" style="margin-top:20px">
    <div class="callout warn">
      <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
      <div><strong>Payments are not live yet.</strong> Crypto checkout (self hosted BTCPay, non custodial)
        lands in a later phase. The buttons below are a placeholder, they will not charge you.</div>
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
"""
    scripts = '<script src="/static/trove-upgrade.js"></script>'
    return _shell(title=f"{BRAND_NAME} pricing", body=body, active="upgrade", scripts=scripts)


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
    scripts = '<script src="/static/trove-admin.js"></script>'
    return _shell(title=f"{BRAND_NAME} operator console", body=body, active="admin", scripts=scripts)
