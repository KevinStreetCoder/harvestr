/* Shared UI helpers for the Trove website: toasts, theme toggle, icon set,
 * small formatters. Mirrors the recorder dashboard (webui.py) so the two
 * surfaces behave identically. */
(function () {
  "use strict";

  // ── Icons (inline stroke SVG on currentColor; never emoji/glyphs) ───────
  const PATHS = {
    check: '<polyline points="20 6 9 17 4 12"/>',
    x: '<circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/>',
    info: '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    alert: '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    close: '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    lock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    eyeoff: '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/>',
    key: '<path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/>',
    copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    chart: '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>',
    users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    zap: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    star: '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
    plus: '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
    search: '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    activity: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
    logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>',
    sun: '<circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>',
    moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
    monitor: '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
    power: '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
  };
  function icon(name, cls) {
    const p = PATHS[name] || "";
    return '<svg class="ic ' + (cls || "") + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + p + "</svg>";
  }

  // ── Toasts ──────────────────────────────────────────────────────────────
  function toast(msg, type) {
    type = type || "info";
    let stack = document.getElementById("toast-stack");
    if (!stack) { stack = document.createElement("div"); stack.id = "toast-stack"; document.body.appendChild(stack); }
    const item = document.createElement("div");
    item.className = "toast-item " + type;
    item.innerHTML = icon(type === "success" ? "check" : type === "error" ? "x" : "info") +
      "<span></span>";
    item.querySelector("span").textContent = msg;
    stack.appendChild(item);
    while (stack.children.length > 5) stack.removeChild(stack.firstChild);
    setTimeout(() => { item.classList.add("hide"); setTimeout(() => item.remove(), 300); }, 3500);
  }

  // ── Theme ───────────────────────────────────────────────────────────────
  function setTheme(t) {
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem("harvestr-theme", t); } catch (_) {}
  }
  function toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    setTheme(cur === "light" ? "dark" : "light");
  }

  // Theme packs: an accent palette on top of the light/dark base. Tokens only
  // (no gradients); "default" clears the override. Persisted in localStorage.
  const PACKS = ["default", "teal", "rose"];
  function getPack() {
    try { const p = localStorage.getItem("trove-pack"); if (PACKS.indexOf(p) >= 0) return p; } catch (_) {}
    return "default";
  }
  function setPack(p) {
    if (PACKS.indexOf(p) < 0) p = "default";
    try { localStorage.setItem("trove-pack", p); } catch (_) {}
    if (p === "default") document.documentElement.removeAttribute("data-pack");
    else document.documentElement.setAttribute("data-pack", p);
    const sel = document.getElementById("pack-select");
    if (sel && sel.value !== p) sel.value = p;
  }

  // ── Button busy / done (inline spinner + flash) ─────────────────────────
  function btnBusy(btn) {
    if (!btn) return () => {};
    const html = btn.innerHTML, dis = btn.disabled;
    btn.disabled = true;
    btn.innerHTML = '<svg class="ic btn-spin" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="2.4" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>' +
      "<span>Working...</span>";
    return () => { btn.innerHTML = html; btn.disabled = dis; };
  }

  // ── Formatters ──────────────────────────────────────────────────────────
  function fmtWhen(epoch) {
    if (!epoch) return "never";
    const d = new Date(epoch * 1000), now = Date.now() / 1000, diff = now - epoch;
    if (diff >= 0 && diff < 60) return "just now";
    if (diff >= 0 && diff < 3600) return Math.floor(diff / 60) + "m ago";
    if (diff >= 0 && diff < 86400) return Math.floor(diff / 3600) + "h ago";
    return d.toLocaleString();
  }
  function fmtDuration(secs) {
    secs = Math.max(0, Math.floor(secs));
    const h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60), s = secs % 60;
    if (h) return h + "h " + m + "m";
    if (m) return m + "m " + s + "s";
    return s + "s";
  }
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); toast("Copied to clipboard", "success"); }
    catch (_) { toast("Copy failed, select and copy manually", "error"); }
  }

  // ── Signed-in reflection (client-only hint) ─────────────────────────────
  // trove-account.js persists the account entropy under this localStorage key
  // (with a legacy sessionStorage fallback). Its mere presence means this device
  // holds an account key, so we can make the signed-in state obvious in the
  // header and nudge the CTAs, without any key handling here (and without the
  // key ever leaving the device).
  function isSignedIn() {
    try {
      return !!(localStorage.getItem("trove-web-account") || sessionStorage.getItem("trove-web-account"));
    } catch (_) { return false; }
  }
  function reflectAuth() {
    const signed = isSignedIn();
    document.body.classList.toggle("signed-in", signed);
    const chip = document.getElementById("acct-chip");
    if (chip) chip.classList.toggle("hidden", !signed);
    if (signed) {
      document.querySelectorAll("[data-cta-start]").forEach((el) => {
        // Keep an arrow icon if the CTA had one; just swap the label text node.
        const svg = el.querySelector("svg");
        el.textContent = "Open my account ";
        if (svg) el.appendChild(svg);
        el.setAttribute("href", "/account");
      });
    }
  }
  document.addEventListener("DOMContentLoaded", reflectAuth);

  window.TroveUI = { icon, toast, setTheme, toggleTheme, setPack, getPack, btnBusy, fmtWhen, fmtDuration, escapeHtml, copyText, reflectAuth, isSignedIn };

  // Wire the theme-pack picker + keep the select in sync on load.
  document.addEventListener("DOMContentLoaded", () => {
    const sel = document.getElementById("pack-select");
    if (sel) {
      sel.value = getPack();
      sel.addEventListener("change", (e) => setPack(e.target.value));
    }
  });
})();
