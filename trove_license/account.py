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
from dataclasses import dataclass, field
from typing import Optional

from . import crypto, mnemonic, state, vault

_SEED_INFO = b"trove-account-ed25519-v1"
_ACCOUNT_ID_INFO = b"trove-account-id-v1"

# Env passphrase for unattended (headless) unlock of an encrypted state. When
# the state is encrypted and this is set, load() uses it automatically so the
# recorder can still start without interactive input.
_PASSPHRASE_ENV = "TROVE_STATE_PASSPHRASE"


class StateLocked(Exception):
    """The on-device account exists but is encrypted and no passphrase was given.

    Callers MUST NOT create a new account in response -- that would orphan the
    encrypted one. Surface a locked state and offer to unlock instead.
    """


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
    # In-memory only (never serialized): the passphrase this account is
    # encrypted with, if any. Set when loaded from / saved to an encrypted state
    # so save() preserves the encryption mode instead of silently downgrading.
    passphrase: Optional[str] = field(default=None, repr=False, compare=False)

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
        """Persist this account, preserving caches and its encryption mode.

        If ``self.passphrase`` is set the root entropy is sealed at rest
        (``entropy_enc``) and no plaintext ``entropy`` is written; otherwise the
        plaintext form is written exactly as before (the default)."""
        data = state.load_state()
        acct: dict = {
            "version": 1,
            "account_id": self.account_id,
            "public_key": self.public_key_b64(),
        }
        if self.passphrase:
            acct["entropy_enc"] = vault.seal(self.entropy, self.passphrase)
        else:
            acct["entropy"] = crypto.b64u_encode(self.entropy)
        data["account"] = acct
        state.save_state(data)

    @staticmethod
    def is_encrypted() -> bool:
        """True iff a persisted account exists and is sealed with a passphrase."""
        acct = state.load_state().get("account") or {}
        return bool(acct.get("entropy_enc"))

    @staticmethod
    def exists() -> bool:
        """True iff any persisted account (plaintext or sealed) is present."""
        acct = state.load_state().get("account") or {}
        return bool(acct.get("entropy") or acct.get("entropy_enc"))

    @classmethod
    def load(cls, passphrase: Optional[str] = None) -> Optional["Account"]:
        """Load the persisted account, or ``None`` if the device has none yet.

        For an encrypted state: use ``passphrase`` (or the ``TROVE_STATE_PASSPHRASE``
        env for headless unlock); raise :class:`StateLocked` if neither is given,
        and :class:`~trove_license.vault.BadPassphrase` if it is wrong."""
        data = state.load_state()
        acct = data.get("account")
        if not acct:
            return None
        if acct.get("entropy_enc"):
            pw = passphrase if passphrase is not None else os.environ.get(_PASSPHRASE_ENV)
            if not pw:
                raise StateLocked("account state is encrypted; a passphrase is required")
            entropy = vault.open_blob(acct["entropy_enc"], pw)  # raises BadPassphrase on wrong pw
            obj = cls.from_entropy(entropy)
            obj.passphrase = pw
            return obj
        return cls.from_entropy(crypto.b64u_decode(acct["entropy"]))

    @classmethod
    def load_or_create(cls) -> "Account":
        """Return the existing account, creating and persisting one on first run.

        If an encrypted account exists but is locked, raise :class:`StateLocked`
        rather than creating a new one (which would orphan the encrypted account)."""
        existing = cls.load()  # may raise StateLocked / BadPassphrase -- do NOT swallow
        if existing is not None:
            return existing
        acct = cls.generate()
        acct.save()
        return acct

    # --- encryption at rest (opt-in, spec §6.2) ---------------------------

    def encrypt_at_rest(self, passphrase: str) -> None:
        """Seal the account on disk under ``passphrase`` (re-writes the state)."""
        if not passphrase:
            raise ValueError("passphrase required")
        self.passphrase = passphrase
        self.save()

    def decrypt_at_rest(self) -> None:
        """Remove at-rest encryption, re-writing the state as plaintext."""
        self.passphrase = None
        self.save()
