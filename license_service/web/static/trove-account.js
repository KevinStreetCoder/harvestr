/* Account page: anonymous onboarding + status. All key handling is local
 * (trove-crypto.js); the seed lives only on this device and is never sent to
 * the server. It is persisted in localStorage so an existing account on this
 * device keeps you signed in across tabs and restarts (the create/recover
 * forms only ever show when there is NO local account). This is the user's own
 * key, on the user's own machine, exactly like the desktop app, and it still
 * never leaves the device. */
(function () {
  "use strict";
  const { toast, btnBusy, fmtWhen, fmtDuration, copyText } = window.TroveUI;
  const SS_KEY = "trove-web-account"; // localStorage: entropy (base64url)

  let account = null;      // current in-memory account (has _secretKey)
  let pendingPhrase = null; // account awaiting phrase acknowledgement

  const $ = (id) => document.getElementById(id);
  function show(view) {
    ["view-loading", "view-welcome", "view-phrase", "view-status"].forEach((v) =>
      $(v).classList.toggle("hidden", v !== view));
  }

  function saveSession(acct) {
    try { localStorage.setItem(SS_KEY, acct._entropyB64); } catch (_) {}
    if (window.TroveUI && window.TroveUI.reflectAuth) window.TroveUI.reflectAuth();
  }
  function clearSession() {
    try { localStorage.removeItem(SS_KEY); } catch (_) {}
    // Clear a legacy sessionStorage copy from older builds too.
    try { sessionStorage.removeItem(SS_KEY); } catch (_) {}
    if (window.TroveUI && window.TroveUI.reflectAuth) window.TroveUI.reflectAuth();
  }

  // ── Status rendering ────────────────────────────────────────────────────
  function renderStatus(ov) {
    $("st-account-id").textContent = ov.account_id;
    const pill = $("st-tier-pill");
    if (ov.paid) {
      pill.className = "pill paid"; pill.innerHTML = '<span class="dot"></span>Paid';
      $("card-free").classList.add("hidden");
      $("kv-expiry").style.display = "flex";
      $("st-expiry").textContent = ov.paid_expiry ? fmtWhen(ov.paid_expiry) + " (" + new Date(ov.paid_expiry * 1000).toLocaleDateString() + ")" : "no expiry";
      $("btn-upgrade").classList.add("hidden");
    } else {
      pill.className = "pill free"; pill.innerHTML = '<span class="dot"></span>Free';
      $("card-free").classList.remove("hidden");
      $("kv-expiry").style.display = "none";
      $("btn-upgrade").classList.remove("hidden");
      const limit = ov.limit, remaining = ov.remaining == null ? 0 : ov.remaining;
      const meter = $("st-meter"); meter.innerHTML = "";
      for (let i = 0; i < limit; i++) {
        const seg = document.createElement("div");
        seg.className = "seg " + (i < remaining ? "on" : "used");
        meter.appendChild(seg);
      }
      $("st-remaining").textContent = remaining + " of " + limit + " free sessions left";
      $("st-reset").textContent = ov.window_reset_at
        ? "a slot frees " + fmtWhen(ov.window_reset_at).replace(" ago", "")
        : "";
      if (ov.window_reset_at) {
        const inSecs = ov.window_reset_at - Math.floor(Date.now() / 1000);
        if (inSecs > 0) $("st-reset").textContent = "next slot frees in " + fmtDuration(inSecs);
      }
    }
    $("st-tier").textContent = ov.paid ? "Paid" + (ov.free_limit_override != null ? " (custom)" : "")
      : "Free" + (ov.free_limit_override != null ? " (custom limit " + ov.limit + ")" : "");
    $("st-cap").textContent = fmtDuration(ov.max_session_seconds) + " per session";
    $("st-lastseen").textContent = fmtWhen(ov.last_seen);
    show("view-status");
  }

  async function loadOverview() {
    const r = await window.TroveCrypto.request(account, "GET", "/account/overview");
    if (r.status === 401) { toast("Signature rejected, check your clock", "error"); return null; }
    if (!r.ok) { toast("Could not load account (" + r.status + ")", "error"); return null; }
    return r.json;
  }

  async function refreshStatus() {
    const ov = await loadOverview();
    if (ov) renderStatus(ov);
  }

  // Signed-in, but the metering service could not be reached right now. We still
  // have a valid local account, so show the status view (never the create/
  // recover forms) with what we know locally and let the user Refresh.
  function renderStatusOffline() {
    $("st-account-id").textContent = account.accountId;
    const pill = $("st-tier-pill");
    pill.className = "pill"; pill.innerHTML = '<span class="dot"></span>Signed in';
    $("card-free").classList.add("hidden");
    $("kv-expiry").style.display = "none";
    $("st-tier").textContent = "waiting for service";
    $("st-cap").textContent = "1h 0m per session";
    $("st-lastseen").textContent = "service unreachable, tap Refresh";
    $("btn-upgrade").classList.remove("hidden");
    show("view-status");
  }

  // ── Flows ───────────────────────────────────────────────────────────────
  function renderPhrase(acct) {
    const grid = $("phrase-grid"); grid.innerHTML = "";
    acct.phrase.split(" ").forEach((w, i) => {
      const cell = document.createElement("div"); cell.className = "word";
      const n = document.createElement("span"); n.className = "n"; n.textContent = (i + 1);
      const word = document.createElement("span"); word.textContent = w;
      cell.appendChild(n); cell.appendChild(word); grid.appendChild(cell);
    });
    $("phrase-ack").checked = false;
    $("btn-phrase-done").disabled = true;
    show("view-phrase");
  }

  async function doCreate(btn) {
    const done = btnBusy(btn);
    try {
      pendingPhrase = await window.TroveCrypto.generateAccount();
      renderPhrase(pendingPhrase);
    } catch (e) { toast("Could not create account: " + e.message, "error"); }
    finally { done(); }
  }

  async function doRecover(btn) {
    const phrase = $("recover-phrase").value.trim();
    if (!phrase) { toast("Paste your recovery phrase first", "error"); return; }
    const done = btnBusy(btn);
    try {
      account = await window.TroveCrypto.accountFromPhrase(phrase);
      saveSession(account);
      const ov = await loadOverview();
      if (ov) { toast("Account recovered", "success"); renderStatus(ov); }
    } catch (e) { toast(e.message, "error"); }
    finally { done(); }
  }

  async function doPhraseDone(btn) {
    if (!pendingPhrase) return;
    const done = btnBusy(btn);
    try {
      account = pendingPhrase; pendingPhrase = null;
      saveSession(account);
      const ov = await loadOverview();   // first signed call registers the account
      if (ov) { toast("Account created", "success"); renderStatus(ov); }
    } catch (e) { toast("Could not register account: " + e.message, "error"); }
    finally { done(); }
  }

  function signOut() {
    account = null; clearSession();
    $("recover-phrase").value = "";
    show("view-welcome");
    toast("Signed out on this device", "info");
  }

  // ── Boot ────────────────────────────────────────────────────────────────
  async function boot() {
    let entropyB64 = null;
    // Prefer the persisted account; fall back to a legacy sessionStorage copy.
    try { entropyB64 = localStorage.getItem(SS_KEY) || sessionStorage.getItem(SS_KEY); } catch (_) {}
    if (entropyB64) {
      try {
        account = await window.TroveCrypto.accountFromEntropyB64(entropyB64);
      } catch (_) {
        // Only a genuinely corrupt stored value (not a usable key) is cleared.
        clearSession(); account = null;
      }
      if (account) {
        // We have a valid local account: show the signed-in status, never the
        // create/recover forms. A transient metering failure keeps us signed in.
        if (window.TroveUI && window.TroveUI.reflectAuth) window.TroveUI.reflectAuth();
        let ov = null;
        try { ov = await loadOverview(); } catch (_) { ov = null; }
        if (ov) renderStatus(ov); else renderStatusOffline();
        return;
      }
    }
    show("view-welcome");
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("btn-create").addEventListener("click", (e) => doCreate(e.currentTarget));
    $("btn-recover").addEventListener("click", (e) => doRecover(e.currentTarget));
    $("btn-copy-phrase").addEventListener("click", () => pendingPhrase && copyText(pendingPhrase.phrase));
    $("phrase-ack").addEventListener("change", (e) => { $("btn-phrase-done").disabled = !e.target.checked; });
    $("btn-phrase-done").addEventListener("click", (e) => doPhraseDone(e.currentTarget));
    $("btn-refresh").addEventListener("click", (e) => { const d = btnBusy(e.currentTarget); refreshStatus().finally(d); });
    $("btn-signout").addEventListener("click", signOut);
    boot();
  });
})();
