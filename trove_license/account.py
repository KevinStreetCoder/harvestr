"""The local anonymous account: id, keypair, and recovery phrase.

Design (spec §4 -- "pseudonymous account, zero PII"):

* The **recovery phrase** is the single root secret. Everything else is derived
  from it deterministically, so the phrase alone rebuilds the whole account.
* ``entropy --(domain hash)--> Ed25519 seed --> public key --(domain hash)-->
  account_id``. The account id is an opaque 128-bit handle; it carries no
  identity and cannot be reversed to a person.
* Losing the phrase = losing the account. We hold no identity to recover
  against, by design.

Nothing here talks to the network. Persistence goes through :mod:`state`.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Optional

from . import crypto, mnemonic, state

_SEED_INFO = b"trove-account-ed25519-v1"
_ACCOUNT_ID_INFO = b"trove-account-id-v1"


def _derive_signing_seed(entropy: bytes) -> bytes:
    """Deterministically derive the 32-byte Ed25519 seed from root entropy."""
    return hashlib.sha256(_SEED_INFO + entropy).digest()


def _derive_account_id(public_key: bytes) -> str:
    """Opaque 128-bit account handle, as 32 lowercase hex chars."""
    return hashlib.sha256(_ACCOUNT_ID_INFO + public_key).hexdigest()[:32]


@dataclass
class Account:
    """An anonymous Trove account. The keypair is held as raw 32-byte values."""

    account_id: str
    private_seed: bytes  # 32-byte Ed25519 private seed (SENSITIVE)
    public_key: bytes  # 32-byte Ed25519 public key
    recovery_phrase: str
    entropy: bytes  # root entropy the phrase encodes

    # --- construction ------------------------------------------------------

    @classmethod
    def from_entropy(cls, entropy: bytes) -> "Account":
        """Build an account deterministically from root entropy bytes."""
        phrase = mnemonic.entropy_to_phrase(entropy)
        seed = _derive_signing_seed(entropy)
        public = crypto.public_from_seed(seed)
        return cls(
            account_id=_derive_account_id(public),
            private_seed=seed,
            public_key=public,
            recovery_phrase=phrase,
            entropy=entropy,
        )

    @classmethod
    def generate(cls, entropy_bytes: int = mnemonic.DEFAULT_ENTROPY_BYTES) -> "Account":
        """Create a brand-new account from fresh OS randomness."""
        return cls.from_entropy(os.urandom(entropy_bytes))

    @classmethod
    def from_recovery_phrase(cls, phrase: str) -> "Account":
        """Recover an existing account from its recovery phrase.

        Raises ``ValueError`` if the phrase is malformed or fails its checksum.
        """
        return cls.from_entropy(mnemonic.phrase_to_entropy(phrase))

    # --- signing -----------------------------------------------------------

    def sign(self, message: bytes) -> bytes:
        """Sign bytes with the account key (used by :mod:`signing`)."""
        return crypto.sign(self.private_seed, message)

    def public_key_b64(self) -> str:
        """base64url form of the public key, as sent to the service."""
        return crypto.b64u_encode(self.public_key)

    # --- persistence -------------------------------------------------------
    # Only non-derivable material (the entropy) is strictly required on disk;
    # we persist the account id too for cheap reads / debugging. The entropy is
    # the sensitive bit and is why this never lives in the recorder config.

    def save(self) -> None:
        """Persist this account into the local state file, preserving caches."""
        data = state.load_state()
        data["account"] = {
            "version": 1,
            "account_id": self.account_id,
            "entropy": crypto.b64u_encode(self.entropy),
            "public_key": self.public_key_b64(),
        }
        state.save_state(data)

    @classmethod
    def load(cls) -> Optional["Account"]:
        """Load the persisted account, or ``None`` if the device has none yet."""
        data = state.load_state()
        acct = data.get("account")
        if not acct:
            return None
        return cls.from_entropy(crypto.b64u_decode(acct["entropy"]))

    @classmethod
    def load_or_create(cls) -> "Account":
        """Return the existing account, creating and persisting one on first run."""
        existing = cls.load()
        if existing is not None:
            return existing
        acct = cls.generate()
        acct.save()
        return acct
