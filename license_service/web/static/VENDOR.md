# Vendored static assets

These third-party / copied files are checked in so the website is self-contained
(no CDN dependency for the account crypto).

## tweetnacl.min.js
- **What:** TweetNaCl.js, the Ed25519 implementation the browser uses to sign
  account requests (same scheme as the desktop app's `cryptography`/PyNaCl).
- **Version:** 1.0.3
- **Source:** https://cdnjs.cloudflare.com/ajax/libs/tweetnacl/1.0.3/nacl.min.js
- **SHA-256:** `973cc5733cc7432e30ee4682098f413094f494bccf76a567c23908c5035ddbbc`
- **License:** The Unlicense (public domain). See https://github.com/dchest/tweetnacl-js

## bip39_english.txt
- **What:** The standard BIP39 English wordlist (2048 words) for the recovery
  phrase. Copied verbatim from `trove_license/data/bip39_english.txt` so the
  website and the desktop app encode phrases identically.
