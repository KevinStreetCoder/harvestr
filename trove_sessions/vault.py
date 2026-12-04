"""The encrypted, local-only session vault.

Layout on disk (in the same per-user state dir as the Phase-1 account, so the
``TROVE_STATE_DIR`` override and 0600 handling are shared)::

    %APPDATA%\\Trove\\vault.enc

The file is a small plaintext JSON *envelope* whose ``ct`` field is the only
secret part, AEAD-encrypted::

    {"v": 1, "alg": "AESGCM", "nonce": "<b64u>", "ct": "<b64u>"}

The plaintext inside ``ct`` is ``{"version": 1, "sites": {site: session_dict}}``.
AEAD (AES-256-GCM, or NaCl SecretBox as a fallback) gives confidentiality *and*
tamper-detection: a wrong key or a flipped byte fails to decrypt rather than
returning garbage.

The key is derived from the account's root entropy (the BIP39 recovery phrase),
with a domain label distinct from every signing use, so the same 24 words that
recover the account also unlock the vault -- one root secret (spec §4).
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import Session

# Domain label for HKDF, kept parallel to trove_license.account's _SEED_INFO /
# _ACCOUNT_ID_INFO so the vault key can never collide with a signing key.
_VAULT_KEY_INFO = b"trove-vault-key-v1"
VAULT_FILENAME = "vault.enc"
_ENVELOPE_VERSION = 1
_PAYLOAD_VERSION = 1

# --- AEAD backend ----------------------------------------------------------
# Prefer `cryptography` (already required for Ed25519); fall back to PyNaCl's
# SecretBox so the vault still works on a PyNaCl-only machine, mirroring
# trove_license.crypto's backend handling.
_AEAD: str
try:  # pragma: no cover - import guard
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes

    _AEAD = "aesgcm"
except Exception:  # pragma: no cover - exercised only without cryptography
    try:
        import nacl.secret  # type: ignore
        import nacl.utils  # type: ignore

        _AEAD = "secretbox"
    except Exception as exc:  # pragma: no cover
        raise ImportError(
            "Trove session vault needs either 'cryptography' or 'PyNaCl'."
        ) from exc

try:  # base64url helpers shared with the licensing wire format
    from trove_license.crypto import b64u_encode, b64u_decode
except Exception:  # pragma: no cover - standalone fallback
    import base64

    def b64u_encode(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def b64u_decode(text: str) -> bytes:
        pad = "=" * (-len(text) % 4)
        return base64.urlsafe_b64decode(text + pad)


class VaultError(Exception):
    """Vault could not be read/decrypted (wrong key, tampering, or corruption)."""


def aead_backend() -> str:
    """Active AEAD backend name (``aesgcm`` or ``secretbox``)."""
    return _AEAD


def derive_vault_key(entropy: bytes) -> bytes:
    """Derive the 32-byte vault key from the account's root entropy.

    Uses HKDF-SHA256 with a vault-specific ``info`` label when ``cryptography``
    is present; falls back to a single SHA-256 extraction otherwise. Either is
    sound here because ``entropy`` is already uniformly random high-entropy
    material -- the KDF's job is domain separation, not stretching a password.
    """
    if not entropy:
        raise ValueError("entropy is required to derive the vault key")
    if _AEAD == "aesgcm":
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=_VAULT_KEY_INFO,
        )
        return hkdf.derive(bytes(entropy))
    import hashlib

    return hashlib.sha256(_VAULT_KEY_INFO + bytes(entropy)).digest()


def _encrypt(key: bytes, plaintext: bytes) -> Dict[str, Any]:
    if _AEAD == "aesgcm":
        nonce = os.urandom(12)
        ct = AESGCM(key).encrypt(nonce, plaintext, None)
        return {
            "v": _ENVELOPE_VERSION,
            "alg": "AESGCM",
            "nonce": b64u_encode(nonce),
            "ct": b64u_encode(ct),
        }
    import nacl.secret  # type: ignore
    import nacl.utils  # type: ignore

    box = nacl.secret.SecretBox(key)
    nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)
    ct = box.encrypt(plaintext, nonce).ciphertext
    return {
        "v": _ENVELOPE_VERSION,
        "alg": "SecretBox",
        "nonce": b64u_encode(nonce),
        "ct": b64u_encode(ct),
    }


def _decrypt(key: bytes, envelope: Dict[str, Any]) -> bytes:
    alg = envelope.get("alg")
    try:
        nonce = b64u_decode(envelope["nonce"])
        ct = b64u_decode(envelope["ct"])
    except (KeyError, ValueError, TypeError) as exc:
        raise VaultError("malformed vault envelope") from exc
    try:
        if alg == "AESGCM":
            if _AEAD != "aesgcm":
                raise VaultError(
                    "vault was written with AES-GCM but 'cryptography' is unavailable"
                )
            return AESGCM(key).decrypt(nonce, ct, None)
        if alg == "SecretBox":
            import nacl.secret  # type: ignore

            return nacl.secret.SecretBox(key).decrypt(ct, nonce)
    except VaultError:
        raise
    except Exception as exc:  # InvalidTag / CryptoError -> wrong key or tamper
        raise VaultError("vault decryption failed (wrong key or tampered file)") from exc
    raise VaultError(f"unknown vault algorithm {alg!r}")


def _default_vault_path() -> Path:
    """vault.enc inside the shared Trove state dir (honours TROVE_STATE_DIR)."""
    try:
        from trove_license.state import state_dir

        return state_dir() / VAULT_FILENAME
    except Exception:  # pragma: no cover - standalone fallback
        override = os.environ.get("TROVE_STATE_DIR")
        if override:
            base = Path(override)
        elif os.name == "nt":
            base = Path(os.environ.get("APPDATA") or str(Path.home())) / "Trove"
        else:
            xdg = os.environ.get("XDG_CONFIG_HOME")
            base = (Path(xdg) if xdg else Path.home() / ".config") / "trove"
        base.mkdir(parents=True, exist_ok=True)
        return base / VAULT_FILENAME


class Vault:
    """Encrypted store of per-site :class:`Session` records.

    Construct with a raw 32-byte ``key`` (tests, or an already-derived key), or
    via :meth:`for_account` to derive the key from a Phase-1 ``Account``.
    """

    def __init__(self, key: bytes, path: Optional[Path] = None) -> None:
        if not key or len(key) != 32:
            raise ValueError("vault key must be exactly 32 bytes")
        self._key = bytes(key)
        self._path = Path(path) if path is not None else _default_vault_path()

    @classmethod
    def for_account(cls, account: Any, path: Optional[Path] = None) -> "Vault":
        """Open the vault for a Phase-1 account (key derived from its entropy)."""
        entropy = getattr(account, "entropy", None)
        if not entropy:
            raise ValueError("account has no root entropy to derive a vault key")
        return cls(derive_vault_key(entropy), path=path)

    @property
    def path(self) -> Path:
        return self._path

    def exists(self) -> bool:
        return self._path.exists()

    # --- raw payload --------------------------------------------------------

    def _load_payload(self) -> Dict[str, Any]:
        if not self._path.exists():
            return {"version": _PAYLOAD_VERSION, "sites": {}}
        try:
            envelope = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VaultError(f"cannot read vault file: {exc}") from exc
        plaintext = _decrypt(self._key, envelope)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except ValueError as exc:
            raise VaultError("vault plaintext is not valid JSON") from exc
        if not isinstance(payload, dict) or "sites" not in payload:
            raise VaultError("vault payload has an unexpected shape")
        return payload

    def _save_payload(self, payload: Dict[str, Any]) -> None:
        plaintext = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        envelope = _encrypt(self._key, plaintext)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(self._path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(envelope, fh, separators=(",", ":"))
            try:
                os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)  # 0600, best effort
            except OSError:
                pass
            os.replace(tmp_name, self._path)
        finally:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)

    # --- public API ---------------------------------------------------------

    def get(self, site: str) -> Optional[Session]:
        """Return the stored session for ``site`` (case-insensitive) or None."""
        payload = self._load_payload()
        entry = _find(payload["sites"], site)
        return Session.from_dict(entry) if entry is not None else None

    def put(self, session: Session) -> None:
        """Store (or replace) a session, keyed by its site."""
        payload = self._load_payload()
        # Replace any existing entry for the same site regardless of case.
        key = _canonical_key(payload["sites"], session.site)
        payload["sites"][key] = session.to_dict()
        self._save_payload(payload)

    def remove(self, site: str) -> bool:
        """Delete the session for ``site``; return True if one was removed."""
        payload = self._load_payload()
        key = _existing_key(payload["sites"], site)
        if key is None:
            return False
        del payload["sites"][key]
        self._save_payload(payload)
        return True

    def list_sites(self) -> List[str]:
        return sorted(self._load_payload()["sites"].keys())

    def sessions(self) -> List[Session]:
        payload = self._load_payload()
        return [Session.from_dict(v) for v in payload["sites"].values()]

    def status(self) -> List[Dict[str, Any]]:
        """UI-safe masked summary of every stored session (no secret values)."""
        return [s.masked() for s in self.sessions()]

    # --- migration ----------------------------------------------------------

    def migrate_from_secret_store(
        self, namespaces: Optional[List[str]] = None, *, overwrite: bool = False
    ) -> List[str]:
        """Pull machine-local ``secret_store`` namespaces into the vault.

        Additive and non-destructive: reads ``secret_store.get_all(ns)`` and
        stores each namespace as a :class:`Session` (site = namespace, the
        creds as its cookie map). Does **not** modify ``secret_store`` itself --
        wiring reads back through the vault is Phase 2.3. Returns the list of
        namespaces migrated.

        ``namespaces`` defaults to every namespace secret_store knows
        (``secret_store.ENV_MAP``). Existing vault entries are skipped unless
        ``overwrite`` is set.
        """
        try:
            import secret_store  # type: ignore
        except Exception:
            return []
        if namespaces is None:
            namespaces = list(getattr(secret_store, "ENV_MAP", {}).keys())
        migrated: List[str] = []
        for ns in namespaces:
            try:
                creds = secret_store.get_all(ns)
            except Exception:
                creds = {}
            if not creds:
                continue
            if not overwrite and self.get(ns) is not None:
                continue
            self.put(Session(site=ns, cookies=creds))
            migrated.append(ns)
        return migrated


# --- case-insensitive site key helpers -------------------------------------


def _existing_key(sites: Dict[str, Any], site: str) -> Optional[str]:
    low = str(site).strip().lower()
    for k in sites:
        if k.lower() == low:
            return k
    return None


def _canonical_key(sites: Dict[str, Any], site: str) -> str:
    return _existing_key(sites, site) or str(site).strip()


def _find(sites: Dict[str, Any], site: str) -> Optional[Dict[str, Any]]:
    k = _existing_key(sites, site)
    return sites[k] if k is not None else None
