/* Trove account crypto for the browser -- the exact scheme the desktop app uses
 * (trove_license/account.py, crypto.py, mnemonic.py, signing.py), so the seed
 * NEVER leaves the device and the server only ever sees signed requests with an
 * opaque account_id. Maximum anonymity is the point (spec §4).
 *
 *   entropy(32B) --BIP39--> 24-word phrase
 *   seed      = SHA256("trove-account-ed25519-v1" || entropy)
 *   pubkey    = Ed25519 public(seed)                       (tweetnacl)
 *   accountId = SHA256("trove-account-id-v1" || pubkey) hex[:32]
 *
 * Requests are signed over canonical JSON {a,b,k,m,p,t} identical to the
 * Python canonical_bytes (sorted keys, no spaces), Ed25519.
 */
(function () {
  "use strict";

  const enc = new TextEncoder();
  const SEED_INFO = enc.encode("trove-account-ed25519-v1");
  const ID_INFO = enc.encode("trove-account-id-v1");

  async function sha256(bytes) {
    const d = await crypto.subtle.digest("SHA-256", bytes);
    return new Uint8Array(d);
  }
  function concat(a, b) {
    const out = new Uint8Array(a.length + b.length);
    out.set(a, 0); out.set(b, a.length); return out;
  }
  function toHex(bytes) {
    let s = "";
    for (const b of bytes) s += b.toString(16).padStart(2, "0");
    return s;
  }
  // base64url without padding (matches crypto.b64u_encode).
  function b64u(bytes) {
    let bin = "";
    for (const b of bytes) bin += String.fromCharCode(b);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  // ── BIP39 wordlist (fetched once, same file the app ships) ──────────────
  let _words = null, _index = null;
  async function wordlist() {
    if (_words) return _words;
    const res = await fetch("/static/bip39_english.txt");
    const txt = await res.text();
    _words = txt.split(/\s+/).filter(Boolean);
    if (_words.length !== 2048) throw new Error("bad wordlist length " + _words.length);
    _index = {}; _words.forEach((w, i) => { _index[w] = i; });
    return _words;
  }
  function bytesToBits(bytes) {
    let s = "";
    for (const b of bytes) s += b.toString(2).padStart(8, "0");
    return s;
  }
  async function entropyToPhrase(entropy) {
    await wordlist();
    const csumBits = (entropy.length * 8) / 32;          // 32B -> 8 bits
    const csum = await sha256(entropy);
    const bits = bytesToBits(entropy) + bytesToBits(csum).slice(0, csumBits);
    const out = [];
    for (let i = 0; i < bits.length; i += 11) out.push(_words[parseInt(bits.slice(i, i + 11), 2)]);
    return out.join(" ");
  }
  async function phraseToEntropy(phrase) {
    await wordlist();
    const words = phrase.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (![12, 15, 18, 21, 24].includes(words.length))
      throw new Error("Recovery phrase must be 12/15/18/21/24 words (got " + words.length + ").");
    let bits = "";
    for (const w of words) {
      if (!(w in _index)) throw new Error("Unknown recovery word: " + w);
      bits += _index[w].toString(2).padStart(11, "0");
    }
    const csumBits = Math.floor(bits.length / 33);
    const entBits = bits.length - csumBits;
    const entropy = new Uint8Array(entBits / 8);
    for (let i = 0; i < entropy.length; i++) entropy[i] = parseInt(bits.slice(i * 8, i * 8 + 8), 2);
    const csum = await sha256(entropy);
    if (bytesToBits(csum).slice(0, csumBits) !== bits.slice(entBits))
      throw new Error("Recovery phrase checksum failed (typo or wrong phrase).");
    return entropy;
  }

  // ── Account from entropy ────────────────────────────────────────────────
  async function accountFromEntropy(entropy) {
    if (!(entropy instanceof Uint8Array) || entropy.length !== 32)
      throw new Error("entropy must be 32 bytes");
    const phrase = await entropyToPhrase(entropy);
    const seed = await sha256(concat(SEED_INFO, entropy));          // 32B Ed25519 seed
    const kp = nacl.sign.keyPair.fromSeed(seed);
    const pub = kp.publicKey;                                        // 32B
    const accountId = toHex(await sha256(concat(ID_INFO, pub))).slice(0, 32);
    return {
      entropy, phrase, accountId,
      pubB64: b64u(pub),
      _secretKey: kp.secretKey,   // 64B tweetnacl secret (SENSITIVE, in-memory)
      _entropyB64: b64u(entropy),
    };
  }
  async function generateAccount() {
    const entropy = crypto.getRandomValues(new Uint8Array(32));
    return accountFromEntropy(entropy);
  }
  async function accountFromPhrase(phrase) {
    return accountFromEntropy(await phraseToEntropy(phrase));
  }
  async function accountFromEntropyB64(b64) {
    // decode base64url
    const pad = b64.length % 4 === 0 ? "" : "=".repeat(4 - (b64.length % 4));
    const bin = atob(b64.replace(/-/g, "+").replace(/_/g, "/") + pad);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return accountFromEntropy(bytes);
  }

  // ── Canonical JSON (matches json.dumps(sort_keys=True, separators=(",",":"))) ──
  function canonical(obj) {
    if (obj === null) return "null";
    if (Array.isArray(obj)) return "[" + obj.map(canonical).join(",") + "]";
    if (typeof obj === "object") {
      const keys = Object.keys(obj).sort();
      return "{" + keys.map((k) => JSON.stringify(k) + ":" + canonical(obj[k])).join(",") + "}";
    }
    return JSON.stringify(obj);
  }

  // ── Signed request ──────────────────────────────────────────────────────
  function signHeaders(account, method, path, body) {
    const t = Math.floor(Date.now() / 1000);
    const payload = {
      a: account.accountId,
      k: account.pubB64,
      m: method.toUpperCase(),
      p: path,
      t: t,
      b: body == null ? {} : body,
    };
    const msg = enc.encode(canonical(payload));
    const sig = nacl.sign.detached(msg, account._secretKey);
    return {
      "X-Trove-Account": account.accountId,
      "X-Trove-Pubkey": account.pubB64,
      "X-Trove-Timestamp": String(t),
      "X-Trove-Signature": b64u(sig),
    };
  }

  // GET requests carry no body (browsers forbid it); the server reads an empty
  // body as {}, and we sign {} to match. POST sends + signs the JSON body.
  async function request(account, method, path, body) {
    method = method.toUpperCase();
    const hasBody = method !== "GET" && method !== "HEAD" && body != null;
    const headers = signHeaders(account, method, path, hasBody ? body : null);
    const init = { method, headers };
    if (hasBody) { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
    const res = await fetch(path, init);
    let json = {};
    try { json = await res.json(); } catch (_) {}
    return { status: res.status, ok: res.ok, json };
  }

  // ── Anonymous local 2nd factor (spec §6.2) ─────────────────────────────
  // Everything here is on-device and third-party-free: a passphrase encrypts
  // the stored key (PBKDF2-SHA256 -> AES-GCM via WebCrypto), and an optional
  // self-provisioned TOTP (HMAC-SHA1) adds a sign-in code. No email/phone/SMS,
  // nothing sent anywhere. Losing the passphrase loses the key unless the
  // 24-word recovery phrase is kept (that is the only reset, by design).
  function b64uDecode(b64) {
    const pad = b64.length % 4 === 0 ? "" : "=".repeat(4 - (b64.length % 4));
    const bin = atob(b64.replace(/-/g, "+").replace(/_/g, "/") + pad);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }
  const PBKDF2_ITER = 210000;
  async function _deriveKey(passphrase, salt) {
    const base = await crypto.subtle.importKey("raw", enc.encode(passphrase), "PBKDF2", false, ["deriveKey"]);
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", salt, iterations: PBKDF2_ITER, hash: "SHA-256" },
      base, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]
    );
  }
  async function encryptRecord(obj, passphrase) {
    const salt = crypto.getRandomValues(new Uint8Array(16));
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const key = await _deriveKey(passphrase, salt);
    const pt = enc.encode(JSON.stringify(obj));
    const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, pt));
    return { v: 1, enc: true, kdf: "PBKDF2-SHA256", iter: PBKDF2_ITER,
             salt: b64u(salt), iv: b64u(iv), ct: b64u(ct) };
  }
  async function decryptRecord(vault, passphrase) {
    const salt = b64uDecode(vault.salt), iv = b64uDecode(vault.iv), ct = b64uDecode(vault.ct);
    const key = await _deriveKey(passphrase, salt);
    let pt;
    try {
      pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv }, key, ct);
    } catch (_) {
      throw new Error("Wrong passphrase");
    }
    return JSON.parse(new TextDecoder().decode(pt));
  }

  // RFC 4648 base32 (no padding needed for our fixed-length secrets).
  const B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  function base32Encode(bytes) {
    let bits = 0, val = 0, out = "";
    for (const b of bytes) {
      val = (val << 8) | b; bits += 8;
      while (bits >= 5) { out += B32[(val >>> (bits - 5)) & 31]; bits -= 5; }
    }
    if (bits > 0) out += B32[(val << (5 - bits)) & 31];
    return out;
  }
  function base32Decode(s) {
    s = (s || "").toUpperCase().replace(/=+$/, "").replace(/\s+/g, "");
    let bits = 0, val = 0; const out = [];
    for (const c of s) {
      const idx = B32.indexOf(c);
      if (idx < 0) throw new Error("Invalid code secret");
      val = (val << 5) | idx; bits += 5;
      if (bits >= 8) { out.push((val >>> (bits - 8)) & 0xff); bits -= 8; }
    }
    return new Uint8Array(out);
  }
  function randomTotpSecret() {
    return base32Encode(crypto.getRandomValues(new Uint8Array(20)));  // 160-bit
  }
  async function _totpAt(secretB32, counter) {
    const keyBytes = base32Decode(secretB32);
    const key = await crypto.subtle.importKey("raw", keyBytes, { name: "HMAC", hash: "SHA-1" }, false, ["sign"]);
    const msg = new Uint8Array(8);
    for (let i = 7; i >= 0; i--) { msg[i] = counter & 0xff; counter = Math.floor(counter / 256); }
    const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, msg));
    const off = mac[mac.length - 1] & 0x0f;
    const bin = ((mac[off] & 0x7f) << 24) | (mac[off + 1] << 16) | (mac[off + 2] << 8) | mac[off + 3];
    return String(bin % 1000000).padStart(6, "0");
  }
  async function totpNow(secretB32) {
    return _totpAt(secretB32, Math.floor(Date.now() / 1000 / 30));
  }
  async function totpVerify(secretB32, code, window) {
    code = (code || "").replace(/\s+/g, "");
    if (!/^\d{6}$/.test(code)) return false;
    const w = window == null ? 1 : window;
    const t = Math.floor(Date.now() / 1000 / 30);
    for (let d = -w; d <= w; d++) {
      if (await _totpAt(secretB32, t + d) === code) return true;
    }
    return false;
  }
  function totpUri(secretB32, label, issuer) {
    const l = encodeURIComponent((issuer || "Trove") + ":" + (label || "account"));
    return "otpauth://totp/" + l + "?secret=" + secretB32 +
           "&issuer=" + encodeURIComponent(issuer || "Trove") + "&algorithm=SHA1&digits=6&period=30";
  }

  window.TroveCrypto = {
    generateAccount, accountFromPhrase, accountFromEntropyB64,
    request, signHeaders, b64u, toHex,
    // 2FA / at-rest encryption (all local)
    encryptRecord, decryptRecord, randomTotpSecret, totpNow, totpVerify, totpUri,
  };
})();
