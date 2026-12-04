"""Mint server-signed entitlement tokens (spec §7).

The service is the only party that can mint; the app can only verify (it embeds
the public key). The wire format matches ``trove_license.tokens`` exactly:

    base64url(canonical_json(payload)) + "." + base64url(signature)

payload = {account_id, tier, expiry, machine_fingerprint, activation_id, issued_at}
"""

from __future__ import annotations

import time
from typing import Optional

from . import _crypto


def mint_entitlement(
    *,
    private_seed: bytes,
    account_id: str,
    tier: str,
    machine_fingerprint: str,
    activation_id: str,
    expiry: Optional[int],
    issued_at: Optional[int] = None,
) -> str:
    """Return a signed entitlement token string."""
    payload = {
        "account_id": account_id,
        "tier": tier,
        "expiry": expiry,
        "machine_fingerprint": machine_fingerprint,
        "activation_id": activation_id,
        "issued_at": int(issued_at if issued_at is not None else time.time()),
    }
    body = _crypto.canonical_bytes(payload)
    sig = _crypto.sign(private_seed, body)
    return f"{_crypto.b64u_encode(body)}.{_crypto.b64u_encode(sig)}"
