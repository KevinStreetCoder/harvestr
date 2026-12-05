/* Account page: anonymous onboarding + status. All key handling is local
 * (trove-crypto.js); the seed lives only on this device and is never sent to
 * the server. It is persisted in localStorage so an existing account on this
 * device keeps you signed in across tabs and restarts (the create/recover
 * forms only ever show when there is NO local account). This is the user's own
 * key, on the user's own machine, exactly like the desktop app, and it still
 * never leaves the device. */
(function () {
  "use strict";
  const { toast, btnBusy, fmtWhen, fmtDuration, copyText, icon } = window.TroveUI;
  const SS_KEY = "trove-web-account"; // localStorage: entropy (base64url)

  let account = null;      // current in-memory account (has _secretKey)
  let pendingPhrase = null; // account awaiting phrase acknowledgement

  const $ = (id) => document.getElementById(id);
  function show(view) {
    ["view-loading", "view-welcome", "view-unlock", "view-phrase", "view-status"].forEach((v) =>
      $(v).classList.toggle("hidden", v !== view));
  }

  // ── Local second factor state (all on-device; spec §6.2) ────────────────
  // secState.passphrase is held in memory only after a successful unlock so the
  // record can be re-saved when a factor is toggled. It is never persisted.
  let secState = { encrypted: false, totp: null, passphrase: null };
  let pendingUnlock = null; // { kind:'enc'|'plain', vault?, record? } during unlock

  function parseStored(raw) {
    if (!raw) return { kind: "empty" };
    let obj = null;
    try { obj = JSON.parse(raw); } catch (_) { obj = null; }
    if (obj && typeof obj === "object" && obj.v) {
      if (obj.enc) return { kind: "enc", vault: obj };
      return { kind: "plain", record: { entropy: obj.entropy, totp: obj.totp || null } };
    }
    return { kind: "plain", record: { entropy: String(raw), totp: null } }; // legacy raw entropy
  }

  // Persist the account record honoring the current second-factor state.
  async function persistAccount() {
    if (!account) return;
    const record = { entropy: account._entropyB64, totp: secState.totp || null };
    let value;
    if (secState.encrypted && secState.passphrase) {
      const vault = await window.TroveCrypto.encryptRecord(record, secState.passphrase);
      value = JSON.stringify(vault);
    } else {
      value = JSON.stringify({ v: 1, enc: false, entropy: record.entropy, totp: record.totp });
    }
    try { localStorage.setItem(SS_KEY, value); } catch (_) {}
    try { sessionStorage.removeItem(SS_KEY); } catch (_) {}
    if (window.TroveUI && window.TroveUI.reflectAuth) window.TroveUI.reflectAuth();
  }

  function saveSession(acct) {
    // First save of a new/recovered account: no 2nd factor yet, plaintext record.
    account = acct;
    secState = { encrypted: false, totp: null, passphrase: null };
    return persistAccount();
  }
  function clearSession() {
    try { localStorage.removeItem(SS_KEY); } catch (_) {}
    try { sessionStorage.removeItem(SS_KEY); } catch (_) {}
    secState = { encrypted: false, totp: null, passphrase: null };
    pendingUnlock = null;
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
    renderDevices(ov);
    loadReferral(ov);
    renderSecurity();
    show("view-status");
  }

  // ── Referral code (account growth only, no content sharing) ─────────────
  let myReferralCode = null;
  async function loadReferral(ov) {
    const card = $("card-referral");
    if (!card) return;
    try {
      const r = await window.TroveCrypto.request(account, "POST", "/referral/code");
      if (!r.ok) { card.style.display = "none"; return; }
      const d = r.json;
      myReferralCode = d.code;
      $("ref-code").textContent = d.code;
      $("ref-bonus").textContent = d.redeem_bonus != null ? d.redeem_bonus : 3;
      const n = d.referral_count || 0;
      const bonus = (ov && ov.bonus_sessions) || d.bonus_sessions || 0;
      let stat = n === 0 ? "No referrals yet." : "You have referred " + n + (n === 1 ? " account." : " accounts.");
      if (bonus > 0) stat += " You have " + bonus + " bonus free " + (bonus === 1 ? "session" : "sessions") + ".";
      $("ref-stat").textContent = stat;
      card.style.display = "";
    } catch (_) {
      card.style.display = "none";
    }
  }

  // ── Device activations (multi-device) ───────────────────────────────────
  // Device management is a paid-tier feature: activations only exist for paid
  // accounts. Fingerprints arrive already masked (trove:xxxx…yyyy); the raw
  // hash never leaves the server.
  function renderDevices(ov) {
    const card = $("card-devices");
    if (!card) return;
    const acts = Array.isArray(ov.activations) ? ov.activations : [];
    const max = ov.max_activations || 2;
    if (!ov.paid && acts.length === 0) { card.style.display = "none"; return; }
    card.style.display = "";
    $("dev-max").textContent = max;
    const count = $("dev-count");
    count.textContent = acts.length + " of " + max + " devices";
    count.className = "pill" + (acts.length >= max ? " free" : "");
    const list = $("dev-list");
    list.innerHTML = "";
    if (acts.length === 0) {
      const empty = document.createElement("div");
      empty.className = "dev-empty";
      empty.textContent = "No devices activated yet. Open the Trove recorder on a machine to activate it.";
      list.appendChild(empty);
      return;
    }
    acts.forEach((d) => {
      const row = document.createElement("div");
      row.className = "dev-row" + (d.current ? " is-current" : "");

      const ic = document.createElement("span");
      ic.className = "dev-ic"; ic.innerHTML = icon("monitor");
      row.appendChild(ic);

      const main = document.createElement("div");
      main.className = "dev-main";
      const idLine = document.createElement("div");
      idLine.className = "dev-id";
      const idSpan = document.createElement("span");
      idSpan.className = "mono"; idSpan.textContent = d.device_masked || "unknown device";
      idLine.appendChild(idSpan);
      if (d.current) {
        const here = document.createElement("span");
        here.className = "dev-here"; here.textContent = "This device";
        idLine.appendChild(here);
      }
      main.appendChild(idLine);
      const meta = document.createElement("div");
      meta.className = "dev-meta";
      const activated = d.created_at ? "Activated " + fmtWhen(d.created_at) : "Activated";
      const seen = d.last_seen ? ", last seen " + fmtWhen(d.last_seen) : "";
      meta.textContent = activated + seen;
      main.appendChild(meta);
      row.appendChild(main);

      const off = document.createElement("button");
      off.className = "ghost xs dev-off";
      off.innerHTML = icon("power") + "<span>Deactivate</span>";
      off.addEventListener("click", (e) => confirmDeactivate(e.currentTarget, d));
      row.appendChild(off);

      list.appendChild(row);
    });
  }

  // Inline two-step confirm (no window.confirm, no modal dependency): the first
  // click arms the button, a second within the window performs the deactivation.
  function confirmDeactivate(btn, device) {
    if (btn.dataset.armed === "1") { doDeactivate(btn, device); return; }
    btn.dataset.armed = "1";
    const original = btn.innerHTML;
    btn.innerHTML = icon("power") + "<span>Confirm?</span>";
    const reset = () => { if (btn.dataset.armed === "1") { btn.dataset.armed = "0"; btn.innerHTML = original; } };
    btn.dataset.resetTimer = String(setTimeout(reset, 8000));
  }

  async function doDeactivate(btn, device) {
    clearTimeout(Number(btn.dataset.resetTimer));
    btn.dataset.armed = "0";
    const done = btnBusy(btn);
    try {
      const r = await window.TroveCrypto.request(account, "POST", "/license/deactivate",
        { activation_id: device.activation_id });
      if (r.status === 401) { toast("Signature rejected, check your clock", "error"); return; }
      if (!r.ok) {
        const reason = (r.json && r.json.reason) || ("error " + r.status);
        toast("Could not deactivate (" + reason + ")", "error");
        return;
      }
      toast("Device deactivated, a slot is free", "success");
      await refreshStatus();  // re-renders the device list from fresh overview
    } catch (e) {
      toast("Could not deactivate: " + e.message, "error");
    } finally {
      done();
    }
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
    // Device + referral cards need the service, but security is fully local.
    if ($("card-devices")) $("card-devices").style.display = "none";
    if ($("card-referral")) $("card-referral").style.display = "none";
    renderSecurity();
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
      let ov = await loadOverview();   // first signed call registers the account
      // Optional: redeem a referral code entered at signup (new account only).
      const codeEl = $("referral-code-input");
      const code = codeEl ? codeEl.value.trim().toUpperCase() : "";
      if (code) {
        try {
          const r = await window.TroveCrypto.request(account, "POST", "/referral/redeem", { code: code });
          if (r.ok) {
            toast("Referral applied, +" + (r.json.redeem_bonus || 0) + " bonus sessions", "success");
            ov = await loadOverview();  // refresh so the bonus shows in the limit
          } else {
            const reason = (r.json && r.json.reason) || ("error " + r.status);
            toast("Referral code not applied (" + reason + ")", "info");
          }
        } catch (_) { toast("Referral code could not be applied", "info"); }
        if (codeEl) codeEl.value = "";
      }
      if (ov) { toast("Account created", "success"); renderStatus(ov); }
    } catch (e) { toast("Could not register account: " + e.message, "error"); }
    finally { done(); }
  }

  function signOut() {
    account = null; clearSession();
    $("recover-phrase").value = "";
    if ($("unlock-pass")) $("unlock-pass").value = "";
    if ($("unlock-totp")) $("unlock-totp").value = "";
    show("view-welcome");
    toast("Signed out on this device", "info");
  }

  async function finalizeSignedIn() {
    if (window.TroveUI && window.TroveUI.reflectAuth) window.TroveUI.reflectAuth();
    let ov = null;
    try { ov = await loadOverview(); } catch (_) { ov = null; }
    if (ov) renderStatus(ov); else renderStatusOffline();
  }

  // ── Unlock (local second factor) ────────────────────────────────────────
  function showUnlockErr(msg) {
    const err = $("unlock-err");
    if (!err) return;
    if (!msg) { err.style.display = "none"; return; }
    err.textContent = msg; err.style.display = "";
  }
  function showUnlock(opts) {
    $("unlock-pass-field").style.display = opts.passphrase ? "" : "none";
    $("unlock-totp-field").style.display = opts.totp ? "" : "none";
    $("unlock-pass").value = ""; $("unlock-totp").value = "";
    showUnlockErr("");
    show("view-unlock");
    const f = opts.passphrase ? $("unlock-pass") : $("unlock-totp");
    if (f) setTimeout(() => f.focus(), 60);
  }
  async function doUnlock(btn) {
    showUnlockErr("");
    const done = btnBusy(btn);
    try {
      if (pendingUnlock && pendingUnlock.kind === "enc") {
        const pass = $("unlock-pass").value;
        if (!pass) { showUnlockErr("Enter your passphrase"); return; }
        let record;
        try { record = await window.TroveCrypto.decryptRecord(pendingUnlock.vault, pass); }
        catch (_) { showUnlockErr("Wrong passphrase"); return; }
        if (record.totp) {
          if ($("unlock-totp-field").style.display === "none") {
            $("unlock-totp-field").style.display = "";
            showUnlockErr("Enter your sign-in code to finish.");
            setTimeout(() => $("unlock-totp").focus(), 60);
            return;
          }
          const code = $("unlock-totp").value;
          if (!code) { showUnlockErr("Enter your sign-in code"); return; }
          if (!(await window.TroveCrypto.totpVerify(record.totp, code))) { showUnlockErr("Wrong or expired code"); return; }
        }
        secState = { encrypted: true, totp: record.totp || null, passphrase: pass };
        account = await window.TroveCrypto.accountFromEntropyB64(record.entropy);
        pendingUnlock = null;
        await finalizeSignedIn();
      } else if (pendingUnlock && pendingUnlock.kind === "plain") {
        const code = $("unlock-totp").value;
        if (!code) { showUnlockErr("Enter your sign-in code"); return; }
        if (!(await window.TroveCrypto.totpVerify(pendingUnlock.record.totp, code))) { showUnlockErr("Wrong or expired code"); return; }
        secState = { encrypted: false, totp: pendingUnlock.record.totp, passphrase: null };
        account = await window.TroveCrypto.accountFromEntropyB64(pendingUnlock.record.entropy);
        pendingUnlock = null;
        await finalizeSignedIn();
      }
    } catch (e) { showUnlockErr(e.message || "Could not unlock"); }
    finally { done(); }
  }

  // ── Security settings (2FA card in the status view) ─────────────────────
  let pendingTotpSecret = null;
  function renderSecurity() {
    const encPill = $("sec-enc-pill"), totpPill = $("sec-totp-pill");
    const encActions = $("sec-enc-actions"), totpActions = $("sec-totp-actions");
    if (!encPill || !encActions) return;
    encPill.className = "pill " + (secState.encrypted ? "on" : "off");
    encPill.textContent = secState.encrypted ? "On" : "Off";
    totpPill.className = "pill " + (secState.totp ? "on" : "off");
    totpPill.textContent = secState.totp ? "On" : "Off";
    const mk = (label, cls, fn) => { const b = document.createElement("button"); b.className = cls; b.textContent = label; b.onclick = fn; return b; };
    encActions.innerHTML = "";
    if (secState.encrypted) {
      encActions.appendChild(mk("Change passphrase", "ghost", () => openPassPanel(true)));
      encActions.appendChild(mk("Remove", "ghost", removePassphrase));
    } else {
      encActions.appendChild(mk("Set a passphrase", "primary", () => openPassPanel(false)));
    }
    totpActions.innerHTML = "";
    if (secState.totp) {
      totpActions.appendChild(mk("Disable sign-in code", "ghost", disableTotp));
    } else {
      totpActions.appendChild(mk("Enable sign-in code", "primary", openTotpPanel));
    }
    $("sec-pass-panel").style.display = "none";
    $("sec-totp-panel").style.display = "none";
  }
  function openPassPanel(isChange) {
    $("sec-pass-label").textContent = isChange ? "New passphrase" : "New passphrase";
    $("sec-pass1").value = ""; $("sec-pass2").value = "";
    $("sec-totp-panel").style.display = "none";
    $("sec-pass-panel").style.display = "";
    setTimeout(() => $("sec-pass1").focus(), 60);
  }
  async function savePassphrase(btn) {
    const p1 = $("sec-pass1").value, p2 = $("sec-pass2").value;
    if (p1.length < 8) { toast("Use at least 8 characters", "error"); return; }
    if (p1 !== p2) { toast("Passphrases do not match", "error"); return; }
    const done = btnBusy(btn);
    try {
      secState.encrypted = true; secState.passphrase = p1;
      await persistAccount();
      toast("Key encrypted on this device", "success");
      renderSecurity();
    } catch (e) { toast("Could not set passphrase: " + e.message, "error"); }
    finally { done(); }
  }
  async function removePassphrase() {
    secState.encrypted = false; secState.passphrase = null;
    await persistAccount();
    toast("Passphrase removed, key stored unencrypted", "info");
    renderSecurity();
  }
  async function openTotpPanel() {
    pendingTotpSecret = window.TroveCrypto.randomTotpSecret();
    $("sec-totp-secret").textContent = pendingTotpSecret;
    const uri = window.TroveCrypto.totpUri(pendingTotpSecret, (account && account.accountId || "account").slice(0, 8), "Trove");
    const a = $("sec-totp-uri"); a.textContent = uri; a.href = uri;
    $("sec-totp-code").value = "";
    $("sec-pass-panel").style.display = "none";
    $("sec-totp-panel").style.display = "";
    setTimeout(() => $("sec-totp-code").focus(), 60);
  }
  async function enableTotp(btn) {
    const code = $("sec-totp-code").value;
    if (!pendingTotpSecret) { toast("Generate a key first", "error"); return; }
    const done = btnBusy(btn);
    try {
      if (!(await window.TroveCrypto.totpVerify(pendingTotpSecret, code))) {
        toast("That code did not match, check your authenticator", "error"); return;
      }
      secState.totp = pendingTotpSecret; pendingTotpSecret = null;
      await persistAccount();
      toast("Sign-in code enabled", "success");
      renderSecurity();
    } catch (e) { toast("Could not enable: " + e.message, "error"); }
    finally { done(); }
  }
  async function disableTotp() {
    secState.totp = null;
    await persistAccount();
    toast("Sign-in code disabled", "info");
    renderSecurity();
  }

  // ── Boot ────────────────────────────────────────────────────────────────
  async function boot() {
    let raw = null;
    try { raw = localStorage.getItem(SS_KEY) || sessionStorage.getItem(SS_KEY); } catch (_) {}
    const parsed = parseStored(raw);
    if (parsed.kind === "empty") { show("view-welcome"); return; }
    if (parsed.kind === "enc") {
      secState = { encrypted: true, totp: null, passphrase: null };
      pendingUnlock = { kind: "enc", vault: parsed.vault };
      showUnlock({ passphrase: true, totp: false });
      return;
    }
    // plaintext record
    secState = { encrypted: false, totp: parsed.record.totp || null, passphrase: null };
    if (parsed.record.totp) {
      pendingUnlock = { kind: "plain", record: parsed.record };
      showUnlock({ passphrase: false, totp: true });
      return;
    }
    try {
      account = await window.TroveCrypto.accountFromEntropyB64(parsed.record.entropy);
    } catch (_) {
      clearSession(); account = null; show("view-welcome"); return;
    }
    await finalizeSignedIn();
  }

  document.addEventListener("DOMContentLoaded", () => {
    // Null-safe binding: a missing element (e.g. an older page template served by
    // a not-yet-restarted process) must not throw and abort boot().
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("btn-create", "click", (e) => doCreate(e.currentTarget));
    on("btn-recover", "click", (e) => doRecover(e.currentTarget));
    on("btn-copy-phrase", "click", () => pendingPhrase && copyText(pendingPhrase.phrase));
    on("phrase-ack", "change", (e) => { const b = $("btn-phrase-done"); if (b) b.disabled = !e.target.checked; });
    on("btn-phrase-done", "click", (e) => doPhraseDone(e.currentTarget));
    on("btn-refresh", "click", (e) => { const d = btnBusy(e.currentTarget); refreshStatus().finally(d); });
    on("btn-signout", "click", signOut);
    on("btn-copy-ref", "click", () => myReferralCode && copyText(myReferralCode));
    // Unlock view
    on("btn-unlock", "click", (e) => doUnlock(e.currentTarget));
    on("unlock-pass", "keydown", (e) => { if (e.key === "Enter") doUnlock($("btn-unlock")); });
    on("unlock-totp", "keydown", (e) => { if (e.key === "Enter") doUnlock($("btn-unlock")); });
    on("btn-unlock-signout", "click", signOut);
    // Security (2FA) card
    on("sec-pass-save", "click", (e) => savePassphrase(e.currentTarget));
    on("sec-pass-cancel", "click", renderSecurity);
    on("sec-totp-enable", "click", (e) => enableTotp(e.currentTarget));
    on("sec-totp-cancel", "click", () => { pendingTotpSecret = null; renderSecurity(); });
    on("sec-totp-copy", "click", () => pendingTotpSecret && copyText(pendingTotpSecret));
    boot();
  });
})();
