"""Sign every request to the license service with the account key (spec §9.1).

Signed requests stop one account spoofing another's quota. The scheme is
symmetric with ``license_service.auth`` and intentionally stateless:

* The request carries the account's **public key**. The service recomputes the
  account id from that key (``account_id == H(domain || public_key)``, see
  :mod:`account`) and rejects any mismatch -- so there is no trust-on-first-use
  window and no way to present a key that is not yours.
* A **timestamp** is folded into the signed bytes; the service rejects stale or
  far-future requests to blunt replay.
* The signature covers method, path, account id, public key, timestamp, and the
  canonical-JSON body, so none of those can be tampered with in transit.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

from . import crypto

# Header names (shared contract with the service).
H_ACCOUNT = "X-Trove-Account"
H_PUBKEY = "X-Trove-PubKey"
H_TIMESTAMP = "X-Trove-Timestamp"
H_SIGNATURE = "X-Trove-Signature"


def canonical_request(
    *,
    method: str,
    path: str,
    account_id: str,
    public_key_b64: str,
    timestamp: int,
    body: Optional[Dict[str, Any]],
) -> bytes:
    """Build the exact bytes that get signed/verified for a request.

    Both the client and :mod:`license_service.auth` must produce this identically.
    """
    return crypto.canonical_bytes(
        {
            "a": account_id,
            "k": public_key_b64,
            "m": method.upper(),
            "p": path,
            "t": int(timestamp),
            "b": body if body is not None else {},
        }
    )


def sign_request(
    account,
    *,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timestamp: Optional[int] = None,
) -> Tuple[Dict[str, str], bytes]:
    """Return ``(headers, canonical_message)`` for an authenticated request.

    ``account`` is a :class:`trove_license.account.Account`. Pass ``headers`` to
    your HTTP client and ``body`` (unchanged) as the JSON payload.
    """
    ts = int(timestamp if timestamp is not None else time.time())
    pub_b64 = account.public_key_b64()
    message = canonical_request(
        method=method,
        path=path,
        account_id=account.account_id,
        public_key_b64=pub_b64,
        timestamp=ts,
        body=body,
    )
    signature = account.sign(message)
    headers = {
        H_ACCOUNT: account.account_id,
        H_PUBKEY: pub_b64,
        H_TIMESTAMP: str(ts),
        H_SIGNATURE: crypto.b64u_encode(signature),
    }
    return headers, message
