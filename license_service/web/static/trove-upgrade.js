/* Pricing page.
 *
 * Default (payments disabled): the Monthly CTA stays disabled and labelled
 * "coming soon" and never attempts a charge. Behind TROVE_PAYMENTS_ENABLED the
 * same button creates an account-tied, signed crypto invoice and shows the
 * checkout. In mock mode a local "simulate payment" fires the signed
 * InvoiceSettled webhook so the whole path works with no funds and no server.
 *
 * All key handling is local (trove-crypto.js); the seed never leaves the device.
 */
(function () {
  "use strict";
  const SS_KEY = "trove-web-account"; // localStorage: entropy (base64url)
  const $ = (id) => document.getElementById(id);

  // Exact required supporting copy, mirrored from pages.py so the two cannot drift.
  const MONTHLY_COPY =
    "The monthly plan ($12 / month) will be paid in crypto via a self-hosted, non-custodial " +
    "BTCPay invoice. That checkout is a later phase, so nothing is charged today. Your free " +
    "account keeps working in the meantime.";

  function readEntropy() {
    try { return localStorage.getItem(SS_KEY) || sessionStorage.getItem(SS_KEY); }
    catch (_) { return null; }
  }

  function setStatus(html, cls) {
    const el = $("checkout-status");
    if (!el) return;
    el.innerHTML = html ? '<div class="callout ' + (cls || "info") + '">' + html + "</div>" : "";
  }

  async function loadAccount() {
    const e = readEntropy();
    if (!e || !window.TroveCrypto) return null;
    try { return await window.TroveCrypto.accountFromEntropyB64(e); }
    catch (_) { return null; }
  }

  // Poll the signed account overview until it flips to paid (bounded).
  async function waitForPaid(account, tries) {
    for (let i = 0; i < (tries || 8); i++) {
      try {
        const r = await window.TroveCrypto.request(account, "GET", "/account/overview");
        if (r && r.ok && r.json && r.json.paid) return true;
      } catch (_) {}
      await new Promise((res) => setTimeout(res, 700));
    }
    return false;
  }

  function openCheckout() { $("checkout-modal").classList.add("show"); }
  function closeCheckout() { $("checkout-modal").classList.remove("show"); }

  async function startCheckout(cfg) {
    setStatus("");
    $("checkout-mock-pay").style.display = "none";
    $("checkout-open").style.display = "none";
    const account = await loadAccount();
    if (!account) {
      $("checkout-title").textContent = "Create a free account first";
      $("checkout-desc").innerHTML =
        'Your anonymous account is what the license binds to. ' +
        '<a href="/account" class="gold">Create a free account</a>, then come back to subscribe.';
      $("checkout-amount").textContent = "";
      $("checkout-invoice").textContent = "";
      openCheckout();
      return;
    }
    $("checkout-amount").textContent = cfg.price + " " + cfg.currency;
    $("checkout-invoice").textContent = "creating…";
    openCheckout();

    let inv;
    try {
      const r = await window.TroveCrypto.request(account, "POST", "/pay/invoice", {});
      if (!r.ok) throw new Error((r.json && r.json.reason) || ("http_" + r.status));
      inv = r.json;
    } catch (err) {
      setStatus("Could not create an invoice: " + (err.message || err), "error");
      $("checkout-invoice").textContent = "failed";
      return;
    }
    $("checkout-invoice").textContent = inv.invoice_id;

    if (inv.mock) {
      const btn = $("checkout-mock-pay");
      btn.style.display = "";
      btn.onclick = async () => {
        btn.disabled = true;
        setStatus("Confirming payment…", "info");
        try {
          const r = await fetch("/pay/mock/settle", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ invoice_id: inv.invoice_id }),
          });
          const j = await r.json();
          if (r.ok && j.ok) {
            const paid = await waitForPaid(account, 8);
            setStatus(
              paid
                ? "Payment confirmed. Your account is now Paid, unlimited recording is unlocked."
                : "Payment recorded. Your account will show Paid shortly.",
              "success"
            );
          } else {
            setStatus("Payment webhook was rejected: " + (j.reason || r.status), "error");
            btn.disabled = false;
          }
        } catch (err) {
          setStatus("Could not confirm payment: " + (err.message || err), "error");
          btn.disabled = false;
        }
      };
    } else if (inv.checkout_link) {
      const a = $("checkout-open");
      a.href = inv.checkout_link;
      a.style.display = "";
      setStatus("Complete the crypto payment in the checkout, this page updates when it settles.", "info");
      waitForPaid(account, 40).then((paid) => {
        if (paid) setStatus("Payment confirmed. Your account is now Paid.", "success");
      });
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const btn = $("btn-subscribe");
    const foot = $("subscribe-foot");

    // Coming-soon fallback stub (used if the button is ever clicked while disabled).
    document.querySelectorAll("button[data-plan]").forEach((b) => {
      b.addEventListener("click", () => {
        if (b.disabled) return;
        if (b.id === "btn-subscribe" && b.dataset.live === "1") return; // live handler below
        $("stub-title").textContent = "Crypto checkout coming soon";
        $("stub-body").textContent = MONTHLY_COPY;
        $("stub-modal").classList.add("show");
      });
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        $("stub-modal").classList.remove("show");
        $("checkout-modal").classList.remove("show");
      }
    });
    $("stub-modal").addEventListener("click", (e) => {
      if (e.target.id === "stub-modal") e.currentTarget.classList.remove("show");
    });
    $("checkout-modal").addEventListener("click", (e) => {
      if (e.target.id === "checkout-modal") e.currentTarget.classList.remove("show");
    });

    // Enablement: a single config flag flips the page from "coming soon" to live.
    let cfg = { enabled: false };
    try {
      const r = await fetch("/pay/config", { cache: "no-store" });
      cfg = await r.json();
    } catch (_) {}

    if (cfg && cfg.enabled && btn) {
      btn.disabled = false;
      btn.removeAttribute("aria-disabled");
      btn.dataset.live = "1";
      btn.textContent = "Subscribe with crypto, " + cfg.price + " " + cfg.currency + " / month";
      const ribbon = document.querySelector(".plan.featured .ribbon");
      if (ribbon) ribbon.remove();
      if (foot) foot.textContent = cfg.mode === "mock"
        ? "Local mock mode: no real funds are moved."
        : "Self-hosted, non-custodial BTCPay checkout.";
      btn.addEventListener("click", () => startCheckout(cfg));
    }
  });
})();
