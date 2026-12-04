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

  window.TroveCrypto = {
    generateAccount, accountFromPhrase, accountFromEntropyB64,
    request, signHeaders, b64u, toHex,
  };
})();
