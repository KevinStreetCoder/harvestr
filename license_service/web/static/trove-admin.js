/* Operator console: headline stats, account list, and subscription/quota
 * management. Gated by the admin token (sent as X-Trove-Admin-Token). The
 * console only ever shows opaque account ids, tiers and usage, never any
 * identity (there is none stored). */
(function () {
  "use strict";
  const { icon, toast, btnBusy, fmtWhen, fmtDuration, escapeHtml } = window.TroveUI;
  const TK = "trove-admin-token";
  const $ = (id) => document.getElementById(id);

  let token = null;
  let page = 0, pageSize = 20, lastQuery = "", lastTotal = 0, currentDetail = null;
  let cfg = {};

  function getToken() { try { return sessionStorage.getItem(TK); } catch (_) { return null; } }
  function setToken(t) { try { t ? sessionStorage.setItem(TK, t) : sessionStorage.removeItem(TK); } catch (_) {} token = t; }

  async function api(method, path, body) {
    const init = { method, headers: { "X-Trove-Admin-Token": token || "" } };
    if (body != null) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
    const res = await fetch(path, init);
    let json = {}; try { json = await res.json(); } catch (_) {}
    return { status: res.status, ok: res.ok, json };
  }

  // ── Views ──────────────────────────────────────────────────────────────
  function showConsole(on) {
    $("admin-login").classList.toggle("hidden", on);
    $("admin-console").classList.toggle("hidden", !on);
  }

  async function login(btn) {
    const t = $("admin-token").value.trim();
    if (!t) { toast("Enter the admin token", "error"); return; }
    setToken(t);
    const done = btnBusy(btn);
    const r = await api("GET", "/admin/api/stats");
    done();
    if (r.status === 403) { toast("Admin is disabled (no TROVE_ADMIN_TOKEN set on the server)", "error"); setToken(null); return; }
    if (!r.ok) { toast("Wrong admin token", "error"); setToken(null); return; }
    $("admin-token").value = "";
    showConsole(true);
    renderStats(r.json);
    loadAccounts(0);
  }

  function logout() { setToken(null); showConsole(false); toast("Signed out", "info"); }

  // ── Stats ──────────────────────────────────────────────────────────────
  function statTile(value, label, cls, hint) {
    return '<div class="stat-box"><div class="value ' + (cls || "") + '">' + value + '</div>' +
      '<div class="label">' + label + '</div>' + (hint ? '<div class="hint">' + hint + "</div>" : "") + "</div>";
  }
  function renderStats(s) {
    cfg = s.config || {};
    const g = $("stat-grid");
    g.innerHTML =
      statTile(s.total_accounts, "Accounts", "accent", s.seen_last_24h + " seen in 24h") +
      statTile(s.active_paid, "Active paid", "good", s.lapsed_paid + " lapsed") +
      statTile(s.active_free, "Free accounts", "", "metered tier") +
      statTile(s.sessions_last_24h, "Sessions 24h", "teal", s.open_sessions + " open now");
    // Activity bars (hourly session starts, last 24h)
    const bars = $("activity-bars"); bars.innerHTML = "";
    const hourly = s.sessions_hourly_24h || [], max = Math.max(1, ...hourly);
    hourly.forEach((n) => {
      const b = document.createElement("div"); b.className = "bar";
      b.style.height = Math.round((n / max) * 100) + "%";
      b.title = n + " session" + (n === 1 ? "" : "s");
      bars.appendChild(b);
    });
    // Subscription breakdown
    $("sub-breakdown").innerHTML =
      subRow("Active paid", s.active_paid, "paid") +
      subRow("Lapsed paid", s.lapsed_paid, "lapsed") +
      subRow("Free", s.active_free, "free");
  }
  function subRow(label, n, cls) {
    return '<div class="row between"><span class="pill ' + cls + '"><span class="dot"></span>' + label +
      '</span><strong style="font-family:var(--font-display);font-size:16px">' + n + "</strong></div>";
  }

  // ── Accounts ───────────────────────────────────────────────────────────
  function tierPill(row) {
    if (row.active) return '<span class="pill paid"><span class="dot"></span>Paid</span>';
    if (row.tier === "paid") return '<span class="pill lapsed"><span class="dot"></span>Lapsed</span>';
    return '<span class="pill free"><span class="dot"></span>Free</span>';
  }
  async function loadAccounts(p) {
    const q = lastQuery;
    const r = await api("GET", "/admin/api/accounts?limit=" + pageSize + "&offset=" + (p * pageSize) +
      (q ? "&query=" + encodeURIComponent(q) : ""));
    if (!r.ok) { toast("Could not load accounts", "error"); return; }
    page = p; lastTotal = r.json.total;
    const rows = r.json.items || [];
    const tb = $("acct-rows"); tb.innerHTML = "";
    $("acct-empty").classList.toggle("hidden", rows.length > 0);
    rows.forEach((row) => {
      const tr = document.createElement("tr"); tr.className = "row-click";
      const usage = row.active ? "unlimited" : (row.sessions_in_window + " / " + row.effective_limit);
      tr.innerHTML =
        '<td class="mono">' + escapeHtml(row.account_id) + "</td>" +
        "<td>" + tierPill(row) + "</td>" +
        "<td>" + usage + "</td>" +
        "<td>" + row.sessions_total + "</td>" +
        "<td>" + fmtWhen(row.last_seen) + "</td>" +
        '<td><button class="xs ghost">Manage</button></td>';
      tr.addEventListener("click", () => openDetail(row.account_id));
      tb.appendChild(tr);
    });
    const from = lastTotal === 0 ? 0 : p * pageSize + 1, to = Math.min(lastTotal, (p + 1) * pageSize);
    $("acct-page").textContent = from + " to " + to + " of " + lastTotal;
    $("btn-acct-prev").disabled = p === 0;
    $("btn-acct-next").disabled = (p + 1) * pageSize >= lastTotal;
  }

  // ── Detail + manage ────────────────────────────────────────────────────
  async function openDetail(accountId) {
    currentDetail = accountId;
    const r = await api("GET", "/admin/api/accounts/" + accountId);
    if (!r.ok) { toast("Could not load account", "error"); return; }
    renderDetail(r.json);
    $("detail-modal").classList.add("show");
  }
  function kv(k, v) { return '<div class="kv"><span class="k">' + k + '</span><span class="v">' + v + "</span></div>"; }
  function renderDetail(d) {
    const a = d.account, snap = d.snapshot, usage = d.usage;
    const paid = snap.paid;
    const expiry = a.paid_expiry ? fmtWhen(a.paid_expiry) + " (" + new Date(a.paid_expiry * 1000).toLocaleString() + ")" : "none";
    const recent = (d.recent_sessions || []).map((s) => {
      const dur = (s.ended_at || s.last_heartbeat) - s.started_at;
      return '<tr><td class="mono">' + escapeHtml(s.session_id.slice(0, 10)) + "</td><td>" +
        new Date(s.started_at * 1000).toLocaleString() + "</td><td>" + fmtDuration(dur) + "</td><td>" +
        (s.ended_at ? escapeHtml(s.stop_reason || "ended") : '<span class="pill teal" style="padding:1px 6px">open</span>') + "</td></tr>";
    }).join("");

    $("detail-body").innerHTML =
      '<div class="mono" style="font-size:12.5px;color:var(--text-2);margin-bottom:12px;overflow-wrap:anywhere">' + escapeHtml(a.account_id) + "</div>" +
      '<div class="card" style="box-shadow:none;margin:0 0 14px">' +
        kv("Tier", paid ? '<span class="pill paid">Paid</span>' : (a.tier === "paid" ? '<span class="pill lapsed">Lapsed</span>' : '<span class="pill free">Free</span>')) +
        kv("Subscription until", expiry) +
        kv("Free limit", (a.free_limit_override != null ? a.free_limit_override + " (custom)" : cfg.free_session_limit + " (default)")) +
        kv("Used in window", usage.sessions_in_window + " / " + snap.limit) +
        kv("Total sessions", usage.sessions_total) +
        kv("Open now", usage.open_sessions) +
        kv("Last seen", fmtWhen(a.last_seen)) +
      "</div>" +

      '<h2 style="font-size:12px;color:var(--text-2);text-transform:uppercase;letter-spacing:.8px;margin:0 0 10px">Subscription</h2>' +
      '<div class="row" style="margin-bottom:8px">' +
        '<input type="number" id="grant-days" min="1" value="30" style="max-width:110px" aria-label="days"/>' +
        '<button class="success" id="btn-grant">Grant / set</button>' +
        '<button class="ghost" id="btn-extend">Extend</button>' +
        '<button class="danger" id="btn-revoke" ' + (paid || a.tier === "paid" ? "" : "disabled") + ">Revoke</button>" +
      "</div>" +
      '<p class="muted" style="font-size:11.5px;margin:0 0 16px">Grant sets a paid term of N days from now. Extend adds N days to the current expiry.</p>' +

      '<h2 style="font-size:12px;color:var(--text-2);text-transform:uppercase;letter-spacing:.8px;margin:0 0 10px">Free quota</h2>' +
      '<div class="row" style="margin-bottom:8px">' +
        '<input type="number" id="limit-val" min="0" placeholder="' + cfg.free_session_limit + '" style="max-width:110px" aria-label="custom limit"/>' +
        '<button class="ghost" id="btn-set-limit">Set custom limit</button>' +
        '<button class="ghost" id="btn-clear-limit" ' + (a.free_limit_override != null ? "" : "disabled") + ">Clear override</button>" +
        '<button class="warn" id="btn-reset-quota">Reset window</button>' +
      "</div>" +
      '<p class="muted" style="font-size:11.5px;margin:0 0 16px">Reset window deletes this account’s in window session rows, restoring the full allowance.</p>' +

      (recent ? '<h2 style="font-size:12px;color:var(--text-2);text-transform:uppercase;letter-spacing:.8px;margin:0 0 8px">Recent sessions</h2>' +
        '<div class="scroll-x"><table><thead><tr><th>Id</th><th>Started</th><th>Duration</th><th>Status</th></tr></thead><tbody>' +
        recent + "</tbody></table></div>" : '<div class="empty">No sessions yet.</div>');

    $("btn-grant").addEventListener("click", (e) => subAction(e.currentTarget, "grant"));
    $("btn-extend").addEventListener("click", (e) => subAction(e.currentTarget, "extend"));
    $("btn-revoke").addEventListener("click", (e) => subAction(e.currentTarget, "revoke"));
    $("btn-set-limit").addEventListener("click", (e) => quotaAction(e.currentTarget, "set_limit"));
    $("btn-clear-limit").addEventListener("click", (e) => quotaAction(e.currentTarget, "clear_limit"));
    $("btn-reset-quota").addEventListener("click", (e) => quotaAction(e.currentTarget, "reset"));
  }

  async function afterMutate(msg) {
    toast(msg, "success");
    await openDetail(currentDetail);         // reload detail
    const stats = await api("GET", "/admin/api/stats");
    if (stats.ok) renderStats(stats.json);
    loadAccounts(page);
  }
  async function subAction(btn, action) {
    const body = { action };
    if (action !== "revoke") body.days = parseInt($("grant-days").value, 10) || 30;
    const done = btnBusy(btn);
    const r = await api("POST", "/admin/api/accounts/" + currentDetail + "/subscription", body);
    done();
    if (!r.ok) { toast(r.json.reason || "Action failed", "error"); return; }
    afterMutate(action === "revoke" ? "Subscription revoked" : "Subscription updated");
  }
  async function quotaAction(btn, action) {
    const body = { action };
    if (action === "set_limit") {
      const v = parseInt($("limit-val").value, 10);
      if (isNaN(v) || v < 0) { toast("Enter a non negative limit", "error"); return; }
      body.limit = v;
    }
    const done = btnBusy(btn);
    const r = await api("POST", "/admin/api/accounts/" + currentDetail + "/quota", body);
    done();
    if (!r.ok) { toast(r.json.reason || "Action failed", "error"); return; }
    const msgs = { set_limit: "Custom limit set", clear_limit: "Override cleared", reset: "Window reset" };
    afterMutate(msgs[action] || "Quota updated");
  }

  // ── Boot ────────────────────────────────────────────────────────────────
  document.addEventListener("DOMContentLoaded", () => {
    token = getToken();
    $("btn-admin-login").addEventListener("click", (e) => login(e.currentTarget));
    $("admin-token").addEventListener("keydown", (e) => { if (e.key === "Enter") login($("btn-admin-login")); });
    $("btn-admin-logout").addEventListener("click", logout);
    $("btn-acct-search").addEventListener("click", () => { lastQuery = $("acct-search").value.trim().toLowerCase().replace(/[^0-9a-f]/g, ""); loadAccounts(0); });
    $("acct-search").addEventListener("keydown", (e) => { if (e.key === "Enter") $("btn-acct-search").click(); });
    $("btn-acct-refresh").addEventListener("click", () => loadAccounts(page));
    $("btn-acct-prev").addEventListener("click", () => loadAccounts(Math.max(0, page - 1)));
    $("btn-acct-next").addEventListener("click", () => loadAccounts(page + 1));
    $("btn-detail-close").addEventListener("click", () => $("detail-modal").classList.remove("show"));
    $("detail-modal").addEventListener("click", (e) => { if (e.target.id === "detail-modal") e.currentTarget.classList.remove("show"); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("detail-modal").classList.remove("show"); });

    if (token) {
      // Validate the stored token; show the console if it still works.
      api("GET", "/admin/api/stats").then((r) => {
        if (r.ok) { showConsole(true); renderStats(r.json); loadAccounts(0); }
        else { setToken(null); showConsole(false); }
      });
    } else { showConsole(false); }
  });
})();
