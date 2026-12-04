# trove_sessions — local encrypted session vault (Phase 2.1)

The foundation for Phase 2 Feature A (private/paid-show capture with the user's
own cookies) and Feature B (anonymous cross-site account vault). See
`docs/PHASE2_FEATURES.md` for the full design and the spec §1 guardrails.

**This package is the vault only.** It does not touch the network, modify
`secret_store`, or wire into the recorder/archive. Attaching a session to a
capture and routing the archive's cookies through the vault is **Phase 2.3**.

## What it does

- Stores per-site `Session` records (cookies + pinned User-Agent + metadata) in
  one **AEAD-encrypted** file (`vault.enc`) in the shared Trove state dir
  (`%APPDATA%\Trove`, or `$TROVE_STATE_DIR`), next to the Phase-1 account.
- **Key = the BIP39 recovery phrase.** `Vault.for_account(account)` derives the
  32-byte vault key from the account's root entropy via HKDF-SHA256 with a
  vault-specific domain label, so the same 24 words that recover the account
  unlock the vault — one root secret (spec §4). Lose the phrase = lose the
  vault, by design.
- AES-256-GCM (via `cryptography`) or NaCl SecretBox fallback: confidentiality
  **and** tamper-detection. A wrong key or a flipped byte raises `VaultError`.
- Only **masked** summaries are ever exposed (`Session.masked()`, `Vault.status()`):
  cookie *names* are shown, values never leave the vault; `repr` hides values.

## Usage

```python
from trove_license.account import Account
from trove_sessions import Vault, importers

account = Account.load_or_create()
vault = Vault.for_account(account)

# Import the user's own session (their legitimate login), three ways:
s = importers.from_netscape_cookies("Chaturbate", "cookies.txt",
                                    domain="chaturbate.com", user_agent="Mozilla/5.0 …")
# or importers.from_cookie_header("Chaturbate", "sessionid=…; csrftoken=…")
# or importers.from_browser("Chaturbate", "firefox", "chaturbate.com", user_agent=…)

vault.put(s)
vault.status()        # UI-safe, no secret values
vault.get("Chaturbate")
```

## Tests

`pytest tests/trove/test_session_vault.py -q` — pure crypto + local filesystem,
no Postgres/network. Covers key derivation + domain separation, encrypt/decrypt
round-trip, wrong-key and tamper rejection, masking/no-leak, the three
importers, and `secret_store` migration.
