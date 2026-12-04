/* Download page: personalises the "get the app" flow for the signed-in device.
 * All key handling is local (trove-crypto.js); the seed never leaves the device.
 * This only reads the local account to show a short handle + license state so
 * the download reads as "their" download, then falls back gracefully when there
 * is no account or the metering service is unreachable. */
(function () {
  "use strict";
  const SS_KEY = "trove-web-account"; // localStorage: entropy (base64url)
  const $ = (id) => document.getElementById(id);

  // Opaque handle, shortened for display only (never anything identifying).
  function shortId(id) {
    if (!id) return "";
    return id.length > 16 ? id.slice(0, 8) + "…" + id.slice(-6) : id;
  }

  function readEntropy() {
    try {
      return localStorage.getItem(SS_KEY) || sessionStorage.getItem(SS_KEY);
    } catch (_) {
      return null;
    }
  }

  async function boot() {
    const entropyB64 = readEntropy();
    if (!entropyB64) {
      $("dl-signin").classList.remove("hidden");
      return;
    }

    let account = null;
    try {
      account = await window.TroveCrypto.accountFromEntropyB64(entropyB64);
    } catch (_) {
      account = null;
    }
    if (!account) {
      $("dl-signin").classList.remove("hidden");
      return;
    }

    // We hold a valid local key: show the signed-in download band.
    $("dl-acct-id").textContent = shortId(account.accountId);
    $("dl-acct").classList.remove("hidden");

    // License state is best-effort; the download works regardless of tier.
    try {
      const r = await window.TroveCrypto.request(account, "GET", "/account/overview");
      if (r && r.ok && r.json) {
        const pill = $("dl-tier-pill");
        if (r.json.paid) {
          pill.className = "pill paid";
          pill.innerHTML = '<span class="dot"></span>Paid';
        } else {
          pill.className = "pill free";
          pill.innerHTML = '<span class="dot"></span>Free pass';
        }
      }
    } catch (_) {
      /* leave the default Free pass pill; never block the download */
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
