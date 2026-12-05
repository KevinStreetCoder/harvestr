/* Lightweight i18n for the Trove website.
 *
 * Scaffolding, not a full translation: English is the base, and any element
 * tagged `data-i18n="key"` (or `data-i18n-ph` / `data-i18n-title` /
 * `data-i18n-aria` for attributes) is swapped to the active language on load
 * and when the language changes. A missing key falls back to the English string
 * (and then to whatever the server rendered), so adding a locale is purely
 * additive: copy the `en` block, translate the values, add it to DICT, and add
 * an <option> to the picker. One extra locale (es) ships here to prove it.
 *
 * Nothing here is sent to the server; the choice lives in localStorage. */
(function () {
  "use strict";

  const STORE_KEY = "trove-lang";

  const DICT = {
    en: {
      "nav.home": "Home",
      "nav.account": "Account",
      "nav.upgrade": "Pricing",
      "nav.download": "Download",
      "nav.remote": "Remote",
      "chip.signedin": "Signed in",
      "lang.label": "Language",
      "pack.label": "Theme",
      "acct.welcome.title": "Your anonymous account",
      "acct.create.title": "Create a new account",
      "acct.create.btn": "Create my anonymous account",
      "acct.referral.field": "Referral code (optional)",
      "acct.recover.title": "Recover an existing account",
      "acct.recover.btn": "Recover account",
      "acct.status.title": "Account status",
      "acct.signout": "Sign out",
      "acct.refresh": "Refresh",
      "acct.upgrade": "Upgrade",
      "acct.devices.title": "Devices",
      "acct.referral.title": "Invite a friend",
      "acct.getapp.title": "Get the Trove app",
    },
    es: {
      "nav.home": "Inicio",
      "nav.account": "Cuenta",
      "nav.upgrade": "Precios",
      "nav.download": "Descargar",
      "nav.remote": "Remoto",
      "chip.signedin": "Sesion iniciada",
      "lang.label": "Idioma",
      "pack.label": "Tema",
      "acct.welcome.title": "Tu cuenta anonima",
      "acct.create.title": "Crear una cuenta nueva",
      "acct.create.btn": "Crear mi cuenta anonima",
      "acct.referral.field": "Codigo de referido (opcional)",
      "acct.recover.title": "Recuperar una cuenta existente",
      "acct.recover.btn": "Recuperar cuenta",
      "acct.status.title": "Estado de la cuenta",
      "acct.signout": "Cerrar sesion",
      "acct.refresh": "Actualizar",
      "acct.upgrade": "Mejorar",
      "acct.devices.title": "Dispositivos",
      "acct.referral.title": "Invita a un amigo",
      "acct.getapp.title": "Obtener la app de Trove",
    },
  };

  function getLang() {
    try {
      const l = localStorage.getItem(STORE_KEY);
      if (l && DICT[l]) return l;
    } catch (_) {}
    return "en";
  }

  function t(key) {
    const lang = getLang();
    return (DICT[lang] && DICT[lang][key]) || DICT.en[key] || key;
  }

  function applyI18n(root) {
    const scope = root || document;
    scope.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.getAttribute("data-i18n"));
    });
    scope.querySelectorAll("[data-i18n-ph]").forEach((el) => {
      el.setAttribute("placeholder", t(el.getAttribute("data-i18n-ph")));
    });
    scope.querySelectorAll("[data-i18n-title]").forEach((el) => {
      el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
    });
    scope.querySelectorAll("[data-i18n-aria]").forEach((el) => {
      el.setAttribute("aria-label", t(el.getAttribute("data-i18n-aria")));
    });
    document.documentElement.setAttribute("lang", getLang());
  }

  function setLang(lang) {
    if (!DICT[lang]) lang = "en";
    try { localStorage.setItem(STORE_KEY, lang); } catch (_) {}
    applyI18n();
    const sel = document.getElementById("lang-select");
    if (sel && sel.value !== lang) sel.value = lang;
  }

  window.TroveI18n = { t, setLang, getLang, applyI18n, languages: Object.keys(DICT) };

  document.addEventListener("DOMContentLoaded", () => {
    const sel = document.getElementById("lang-select");
    if (sel) {
      sel.value = getLang();
      sel.addEventListener("change", (e) => setLang(e.target.value));
    }
    applyI18n();
  });
})();
