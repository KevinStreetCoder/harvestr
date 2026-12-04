"""Trove local session vault (Phase 2.1 foundation).

An **encrypted, local-only** store of the user's own per-site login sessions
(cookies + matching User-Agent), plus the importers that fill it. This is the
foundation for Phase 2 Feature A (private/paid-show capture with the user's own
cookies) and Feature B (anonymous cross-site account vault) described in
``docs/PHASE2_FEATURES.md``.

Guardrails baked in (spec §1 / §4):

* **Local only.** Nothing here touches the network. Sessions never leave the
  machine; the license service only ever sees ``account_id`` + counters.
* **Encrypted at rest.** The vault file is AEAD-encrypted (AES-256-GCM, or
  NaCl SecretBox when ``cryptography`` is absent). The key is derived from the
  Phase-1 BIP39 recovery phrase -- the product's single root secret (owner
  decision, 2026-12-04). Lose the phrase = lose the vault, by design.
* **No secret ever displayed or logged.** Only masked, UI-safe summaries are
  exposed (cookie *names* are not secret; values never leave the vault).

This module is deliberately self-contained: it does **not** modify
``secret_store`` or wire into the recorder / archive yet. Attaching a session to
a capture and routing the archive's cookies through the vault is Phase 2.3.
"""

from __future__ import annotations

from .models import Session
from .vault import Vault, VaultError, derive_vault_key
from . import importers

__all__ = [
    "Session",
    "Vault",
    "VaultError",
    "derive_vault_key",
    "importers",
]
