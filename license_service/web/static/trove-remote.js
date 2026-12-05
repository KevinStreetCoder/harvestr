/* Remote-control dashboard: pairs with the user's LOCAL Trove recorder and
 * drives it for control + status only, over the recorder's hardened bridge.
 * The bridge token is bound to this origin and stored locally; media never
 * leaves the user's machine (this page only ever sees status + control acks). */
(function () {
  "use strict";
  const { toast, btnBusy, fmtWhen } = window.TroveUI;
  const $ = (id) => document.getElementById(id);
  const KEY = "trove-remote"; // { agent, token }

  let conn = null; // { agent, token }
  let sites = [];

  function load() { try { return JSON.parse(localStorage.getItem(KEY) || "null"); } catch (_) { return null; } }
  function save(c) { try { localStorage.setItem(KEY, JSON.stringify(c)); } catch (_) {} }
  function clear() { try { localStorage.removeItem(KEY); } catch (_) {} }
  function normAgent(u) { return (u || "").trim().replace(/\/+$/, ""); }

  function showConnect() { $("rc-connect").classList.remove("hidden"); $("rc-dash").classList.add("hidden"); }
  function showDash() { $("rc-connect").classList.add("hidden"); $("rc-dash").classList.remove("hidden"); }
  function err(msg) { const e = $("rc-err"); if (!msg) { e.style.display = "none"; return; } e.textContent = msg; e.style.display = ""; }

  async function bridge(method, path, body) {
    const init = { method, headers: { "X-Trove-Bridge": conn.token } };
    if (body != null) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
    const res = await fetch(conn.agent + path, init);
    let json = {}; try { json = await res.json(); } catch (_) {}
    return { status: res.status, ok: res.ok, json };
  }

  async function doPair(btn) {
    err("");
    const agent = normAgent($("rc-agent").value);
    const code = $("rc-code").value.trim();
    if (!/^https?:\/\//.test(agent)) { err("Enter the agent address, e.g. http://127.0.0.1:7860"); return; }
    if (!code) { err("Enter the pairing code shown on your recorder"); return; }
    const done = btnBusy(btn);
    try {
      let res;
      try {
        res = await fetch(agent + "/api/bridge/pair", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
        });
      } catch (_) {
        err("Could not reach the agent. Is the recorder running at that address, with remote access on?");
        return;
      }
      let j = {}; try { j = await res.json(); } catch (_) {}
      if (!res.ok || !j.token) {
        const reasons = {
          bridge_disabled: "Remote access is off on the recorder (enable it, then pair).",
          origin_not_allowed: "This dashboard's address is not allowed by the recorder.",
          no_active_pairing: "No pairing in progress. Start pairing on the recorder first.",
          bad_code: "That code did not match. Check the recorder and try again.",
          too_many_attempts: "Too many tries. Start a new pairing on the recorder.",
        };
        err(reasons[j.reason || j.error] || ("Pairing failed (" + res.status + ")"));
        return;
      }
      conn = { agent, token: j.token };
      save(conn);
      $("rc-code").value = "";
      toast("Paired with your recorder", "success");
      await refreshDash();
      showDash();
    } finally { done(); }
  }

  function renderSites() {
    const sel = $("rc-site");
    const cur = sel.value;
    sel.innerHTML = "";
    if (!sites.length) { const o = document.createElement("option"); o.value = ""; o.textContent = "site"; sel.appendChild(o); return; }
    sites.forEach((s) => { const o = document.createElement("option"); o.value = s; o.textContent = s; sel.appendChild(o); });
    if (cur) sel.value = cur;
  }

  function renderModels(models) {
    const box = $("rc-models");
    box.innerHTML = "";
    if (!models.length) { const e = document.createElement("div"); e.className = "dev-empty"; e.textContent = "No models tracked yet."; box.appendChild(e); return; }
    models.forEach((m) => {
      const row = document.createElement("div"); row.className = "dev-row";
      const main = document.createElement("div"); main.className = "dev-main";
      const id = document.createElement("div"); id.className = "dev-id";
      const u = document.createElement("span"); u.textContent = m.username || "?";
      id.appendChild(u);
      if (m.site) { const s = document.createElement("span"); s.className = "dev-here"; s.textContent = m.site; id.appendChild(s); }
      main.appendChild(id);
      const meta = document.createElement("div"); meta.className = "dev-meta";
      const recording = String(m.status || "").toUpperCase() === "RECORDING";
      meta.textContent = "Status: " + (m.status || "unknown") + (recording ? " (recording now)" : "");
      main.appendChild(meta);
      row.appendChild(main);
      const mk = (label, cls, act) => { const b = document.createElement("button"); b.className = cls; b.textContent = label; b.onclick = (e) => modelAction(act, m, e.currentTarget); return b; };
      row.appendChild(mk(m.running ? "Stop" : "Start", "ghost xs", m.running ? "stop" : "start"));
      row.appendChild(mk("Remove", "ghost xs dev-off", "remove"));
      box.appendChild(row);
    });
  }

  async function refreshDash() {
    let r;
    try { r = await bridge("GET", "/api/bridge/status"); }
    catch (_) { toast("Lost connection to the recorder", "error"); return; }
    if (r.status === 401) { toast("Pairing expired, pair again", "error"); disconnect(); return; }
    if (!r.ok) { toast("Could not load status (" + r.status + ")", "error"); return; }
    const d = r.json;
    $("rc-agent-shown").textContent = conn.agent;
    const acct = d.account || {};
    $("rc-account").textContent = acct.account_masked ? (acct.account_masked + " (" + (acct.paid ? "Paid" : (acct.tier || "free")) + ")") : "unknown";
    const rec = (d.summary && d.summary.recording) || 0;
    $("rc-recording").textContent = rec ? (rec + " active") : "none";
    sites = d.sites || [];
    renderSites();
    renderModels(d.models || []);
  }

  async function addModel(btn) {
    const username = $("rc-user").value.trim();
    const site = $("rc-site").value;
    if (!username || !site) { toast("Enter a username and pick a site", "error"); return; }
    const done = btnBusy(btn);
    try {
      const r = await bridge("POST", "/api/bridge/model/add", { username, site });
      if (r.ok) { toast("Tracking " + username, "success"); $("rc-user").value = ""; await refreshDash(); }
      else { toast("Could not track (" + ((r.json && (r.json.error || r.json.reason)) || r.status) + ")", "error"); }
    } finally { done(); }
  }

  async function modelAction(action, m, btn) {
    const path = { start: "/api/bridge/model/start", stop: "/api/bridge/model/stop", remove: "/api/bridge/model/remove" }[action];
    const done = btnBusy(btn);
    try {
      const r = await bridge("POST", path, { username: m.username, site: m.site });
      if (r.ok) { toast(action + " ok", "success"); await refreshDash(); }
      else { toast("Action failed (" + ((r.json && (r.json.error || r.json.reason)) || r.status) + ")", "error"); }
    } finally { done(); }
  }

  function disconnect() {
    conn = null; clear(); sites = [];
    showConnect();
    toast("Disconnected", "info");
  }

  async function boot() {
    const c = load();
    if (c && c.agent && c.token) {
      conn = c;
      try {
        const r = await bridge("GET", "/api/bridge/status");
        if (r.ok) { await refreshDash(); showDash(); return; }
      } catch (_) {}
      // stored but not usable (expired / recorder down): keep the agent prefilled
      $("rc-agent").value = c.agent;
    }
    showConnect();
  }

  document.addEventListener("DOMContentLoaded", () => {
    const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    on("rc-pair", "click", (e) => doPair(e.currentTarget));
    on("rc-code", "keydown", (e) => { if (e.key === "Enter") doPair($("rc-pair")); });
    on("rc-unpair", "click", disconnect);
    on("rc-refresh", "click", (e) => { const d = btnBusy(e.currentTarget); refreshDash().finally(d); });
    on("rc-add", "click", (e) => addModel(e.currentTarget));
    boot();
  });
})();
