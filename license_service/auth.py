"""Verify account-signed requests (spec §9.1).

Mirror image of ``trove_license.signing``. Two cryptographic checks make request
spoofing infeasible without storing any trust state:

1. **Identity binding** -- the account id is defined as
   ``sha256("trove-account-id-v1" || public_key)[:16] -> hex``. The request
   carries its public key; the server recomputes the id and rejects a mismatch.
   To bill another account's quota you would have to find a public key that
   hashes to their id, i.e. break SHA-256. No trust-on-first-use window exists.
2. **Signature** -- an Ed25519 signature over the canonical (method, path,
   account, pubkey, timestamp, body) bytes, with a timestamp-skew check to blunt
   replay.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from . import _crypto

# Header names (shared contract with the client).
H_ACCOUNT = "x-trove-account"
H_PUBKEY = "x-trove-pubkey"
H_TIMESTAMP = "x-trove-timestamp"
H_SIGNATURE = "x-trove-signature"

_ACCOUNT_ID_INFO = b"trove-account-id-v1"


class AuthError(Exception):
    """Raised when a request fails authentication; ``reason`` is machine-readable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def derive_account_id(public_key: bytes) -> str:
    return hashlib.sha256(_ACCOUNT_ID_INFO + public_key).hexdigest()[:32]


def canonical_request(
    *,
    method: str,
    path: str,
    account_id: str,
    public_key_b64: str,
    timestamp: int,
    body: Optional[Dict[str, Any]],
) -> bytes:
    return _crypto.canonical_bytes(
        {
            "a": account_id,
            "k": public_key_b64,
            "m": method.upper(),
            "p": path,
            "t": int(timestamp),
            "b": body if body is not None else {},
        }
    )


@dataclass
class AuthContext:
    account_id: str
    public_key: bytes
    public_key_b64: str


def verify_request(
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: Optional[Dict[str, Any]],
    now: Optional[int] = None,
    max_skew_seconds: int = 300,
) -> AuthContext:
    """Authenticate a request. Returns an :class:`AuthContext` or raises AuthError."""
    # Header lookup is case-insensitive (Starlette gives a case-insensitive map,
    # but normalize anyway so plain dicts work in tests).
    lower = {k.lower(): v for k, v in headers.items()}
    account_id = lower.get(H_ACCOUNT)
    pub_b64 = lower.get(H_PUBKEY)
    ts_raw = lower.get(H_TIMESTAMP)
    sig_b64 = lower.get(H_SIGNATURE)
    if not (account_id and pub_b64 and ts_raw and sig_b64):
        raise AuthError("missing_auth_headers")

    try:
        public_key = _crypto.b64u_decode(pub_b64)
        signature = _crypto.b64u_decode(sig_b64)
        timestamp = int(ts_raw)
    except Exception as exc:  # noqa: BLE001
        raise AuthError("malformed_auth_headers") from exc

    if len(public_key) != 32:
        raise AuthError("bad_public_key")

    if derive_account_id(public_key) != account_id:
        raise AuthError("account_id_pubkey_mismatch")

    now_ts = int(now if now is not None else time.time())
    if abs(now_ts - timestamp) > max_skew_seconds:
        raise AuthError("stale_timestamp")

    message = canonical_request(
        method=method,
        path=path,
        account_id=account_id,
        public_key_b64=pub_b64,
        timestamp=timestamp,
        body=body,
    )
    if not _crypto.verify(public_key, message, signature):
        raise AuthError("bad_signature")

    return AuthContext(account_id=account_id, public_key=public_key, public_key_b64=pub_b64)
