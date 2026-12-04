/* Pricing page: the upgrade CTA is a Phase 3 placeholder. Crypto checkout
 * (self-hosted BTCPay, non-custodial) is not wired yet, so the button is
 * disabled and labelled "coming soon" and never attempts a charge. If the
 * button is ever re-enabled, clicking it only explains the plan. */
(function () {
  "use strict";
  // Exact required supporting copy, mirrored from pages.py so the two cannot
  // drift. (The monthly plan is the only paid plan today.)
  const MONTHLY_COPY =
    "The monthly plan ($12 / month) will be paid in crypto via a self-hosted, non-custodial " +
    "BTCPay invoice. That checkout is a later phase, so nothing is charged today. Your free " +
    "account keeps working in the meantime.";

  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("button[data-plan]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return; // disabled CTA: nothing to charge, by design
        document.getElementById("stub-title").textContent = "Crypto checkout coming soon";
        document.getElementById("stub-body").textContent = MONTHLY_COPY;
        document.getElementById("stub-modal").classList.add("show");
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") document.getElementById("stub-modal").classList.remove("show");
    });
    document.getElementById("stub-modal").addEventListener("click", (e) => {
      if (e.target.id === "stub-modal") e.currentTarget.classList.remove("show");
    });
  });
})();
