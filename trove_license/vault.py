"""Optional encryption-at-rest for the on-device account state (spec §6.2).

The account's root entropy is the whole account. By default it is stored as
base64url plaintext in ``account.json`` (owner-only perms), exactly as before.
This module lets the user OPT IN to encrypting it with a passphrase:

    entropy  --(scrypt KDF over passphrase)-->  key  --(AEAD)-->  sealed blob

A memory-hard KDF (scrypt) makes a stolen ``account.json`` expensive to attack,
and the AEAD (AES-GCM via ``cryptography``, or NaCl ``SecretBox`` as a fallback)
means a wrong passphrase simply fails to open it. The recovery phrase is still
the ultimate recovery path: losing the passphrase loses nothing if the 24 words
are kept (re-recover, then re-seal). Nothing here talks to the network, and the
passphrase is never stored.

The sealed blob is a small JSON dict (all binary fields base64url) so it drops
straight into the existing state file.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict

from . import crypto  # for b64u_encode / b64u_decode

# scrypt work factor. n=2**15 (32768), r=8, p=1 is ~16 MiB / ~tens of ms, a
# sensible desktop default (OWASP-ish). Stored in the blob so params can rise
# later without breaking old blobs.
_SCRYPT_N = 1 << 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_KEYLEN = 32
_SALT_LEN = 16


class BadPassphrase(Exception):
    """Raised when a sealed blob cannot be opened with the given passphrase."""


def _derive_key(passphrase: str, salt: bytes, *, n: int, r: int, p: int) -> bytes:
    if not passphrase:
        raise BadPassphrase("empty passphrase")
    # scrypt needs ~128*N*r bytes; OpenSSL's default maxmem (32 MiB) is exactly
    # at our n=2**15,r=8 point, so pass an explicit limit with a little slack.
    maxmem = 128 * n * r + (1 << 20)
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          dklen=_KEYLEN, maxmem=maxmem)


def _aead_encrypt(key: bytes, plaintext: bytes) -> Dict[str, str]:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(12)
        ct = AESGCM(key).encrypt(nonce, plaintext, None)
        return {"alg": "AES-GCM", "nonce": crypto.b64u_encode(nonce), "ct": crypto.b64u_encode(ct)}
    except Exception:  # noqa: BLE001 - fall back to NaCl SecretBox
        import nacl.secret  # type: ignore
        import nacl.utils  # type: ignore
        box = nacl.secret.SecretBox(key)
        nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)
        ct = bytes(box.encrypt(plaintext, nonce).ciphertext)
        return {"alg": "secretbox", "nonce": crypto.b64u_encode(nonce), "ct": crypto.b64u_encode(ct)}


def _aead_decrypt(key: bytes, alg: str, nonce: bytes, ct: bytes) -> bytes:
    if alg == "AES-GCM":
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            return AESGCM(key).decrypt(nonce, ct, None)
        except Exception as exc:  # noqa: BLE001
            raise BadPassphrase("wrong passphrase or corrupt blob") from exc
    if alg == "secretbox":
        import nacl.secret  # type: ignore
        import nacl.exceptions  # type: ignore
        try:
            return bytes(nacl.secret.SecretBox(key).decrypt(nonce + ct))
        except Exception as exc:  # noqa: BLE001
            raise BadPassphrase("wrong passphrase or corrupt blob") from exc
    raise BadPassphrase(f"unknown AEAD alg: {alg}")


def seal(plaintext: bytes, passphrase: str) -> Dict[str, Any]:
    """Encrypt ``plaintext`` under ``passphrase``; return a JSON-safe blob."""
    salt = os.urandom(_SALT_LEN)
    key = _derive_key(passphrase, salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    blob = {
        "v": 1, "kdf": "scrypt", "n": _SCRYPT_N, "r": _SCRYPT_R, "p": _SCRYPT_P,
        "salt": crypto.b64u_encode(salt),
    }
    blob.update(_aead_encrypt(key, plaintext))
    return blob


def open_blob(blob: Dict[str, Any], passphrase: str) -> bytes:
    """Decrypt a :func:`seal` blob; raise :class:`BadPassphrase` on any failure."""
    try:
        salt = crypto.b64u_decode(blob["salt"])
        n, r, p = int(blob["n"]), int(blob["r"]), int(blob["p"])
        alg = str(blob["alg"])
        nonce = crypto.b64u_decode(blob["nonce"])
        ct = crypto.b64u_decode(blob["ct"])
    except Exception as exc:  # noqa: BLE001
        raise BadPassphrase("malformed sealed blob") from exc
    key = _derive_key(passphrase, salt, n=n, r=r, p=p)
    return _aead_decrypt(key, alg, nonce, ct)
