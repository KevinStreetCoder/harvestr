/* Pricing page: the upgrade CTAs are a Phase 3 placeholder. Crypto checkout
 * (self hosted BTCPay, non custodial) is not wired yet, so the button explains
 * that and never attempts a charge. */
(function () {
  "use strict";
  const PLANS = {
    monthly: { name: "Monthly", price: "$12 / month" },
    yearly: { name: "Yearly", price: "$108 / year" },
  };
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("button[data-plan]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const plan = PLANS[btn.dataset.plan] || PLANS.monthly;
        document.getElementById("stub-title").textContent = plan.name + " plan, crypto checkout coming soon";
        document.getElementById("stub-body").textContent =
          "The " + plan.name.toLowerCase() + " plan (" + plan.price + ") will be paid in crypto via a " +
          "self hosted, non custodial BTCPay invoice. That checkout is a later phase, so nothing is " +
          "charged today. Your free account keeps working in the meantime.";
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
