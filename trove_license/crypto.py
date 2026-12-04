"""Low-level crypto + canonical-serialization helpers for Trove licensing.

Everything here is deliberately tiny and dependency-light so the exact same
wire format can be reproduced on the server side (``license_service``) without
either side importing the other. Only ``cryptography`` (Ed25519) is required;
PyNaCl is used transparently as a fallback if ``cryptography`` is missing.

Wire conventions shared by the app and the service:

* **Canonical JSON** -- ``json.dumps(obj, sort_keys=True, separators=(",", ":"))``
  encoded as UTF-8. Deterministic, so a signature over it is reproducible.
* **base64url without padding** for every binary blob that travels as text.
* **Ed25519** for all signatures (account request signing + entitlement tokens).
"""

from __future__ import annotations

import base64
import json
from typing import Any, Tuple

# --- Ed25519 backend -------------------------------------------------------
# Prefer `cryptography`; fall back to PyNaCl so the module still works on a
# machine that only has one of them (spec §1: "cryptography ... fall back to
# PyNaCl if needed").

_BACKEND: str

try:  # pragma: no cover - import guard
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.exceptions import InvalidSignature

    _BACKEND = "cryptography"
except Exception:  # pragma: no cover - exercised only without cryptography
    try:
        import nacl.signing  # type: ignore
        import nacl.exceptions  # type: ignore

        _BACKEND = "pynacl"
    except Exception as exc:  # pragma: no cover
        raise ImportError(
            "Trove licensing needs either 'cryptography' or 'PyNaCl' installed."
        ) from exc


def backend() -> str:
    """Return the active Ed25519 backend name (``cryptography`` or ``pynacl``)."""
    return _BACKEND


# --- base64url -------------------------------------------------------------

def b64u_encode(raw: bytes) -> str:
    """base64url-encode without trailing ``=`` padding."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    """Decode base64url text, tolerating missing padding."""
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


# --- canonical JSON --------------------------------------------------------

def canonical_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` to deterministic canonical-JSON bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


# --- Ed25519 key handling --------------------------------------------------
# Keys move around as 32-byte raw seeds/points, base64url-encoded, so neither
# side depends on a PEM format or on a specific backend's object type.

def gen_private_seed() -> bytes:
    """Return a fresh random 32-byte Ed25519 private seed."""
    if _BACKEND == "cryptography":
        return Ed25519PrivateKey.generate().private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
    import nacl.signing  # type: ignore

    return bytes(nacl.signing.SigningKey.generate())


def public_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte raw public key from a 32-byte private seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 private seed must be exactly 32 bytes")
    if _BACKEND == "cryptography":
        sk = Ed25519PrivateKey.from_private_bytes(seed)
        return sk.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    import nacl.signing  # type: ignore

    return bytes(nacl.signing.SigningKey(seed).verify_key)


def sign(seed: bytes, message: bytes) -> bytes:
    """Sign ``message`` with the private ``seed``; return the 64-byte signature."""
    if _BACKEND == "cryptography":
        return Ed25519PrivateKey.from_private_bytes(seed).sign(message)
    import nacl.signing  # type: ignore

    return nacl.signing.SigningKey(seed).sign(message).signature


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Return ``True`` iff ``signature`` is valid for ``message`` under ``public_key``."""
    try:
        if _BACKEND == "cryptography":
            Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
            return True
        import nacl.signing  # type: ignore

        nacl.signing.VerifyKey(public_key).verify(message, signature)
        return True
    except Exception:
        return False


def keypair() -> Tuple[bytes, bytes]:
    """Return a fresh ``(private_seed, public_key)`` pair as raw bytes."""
    seed = gen_private_seed()
    return seed, public_from_seed(seed)
