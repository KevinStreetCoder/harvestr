"""Entitlement-token format + verify-only side (spec §7).

The license service holds the **private** key and *mints* these tokens; the app
embeds only the **public** key and can therefore *verify* but never *forge* a
token. That asymmetry is the whole point: a user can patch a local boolean, but
cannot manufacture a server-signed entitlement.

Token wire format (compact, JWS-like but Ed25519):

    base64url(canonical_json(payload)) + "." + base64url(signature)

Payload fields (spec §7):
    account_id, tier, expiry (epoch seconds or null), machine_fingerprint,
    activation_id, issued_at (epoch seconds)

The public key is resolved from, in order: an explicit argument, the
``TROVE_LICENSE_PUBKEY`` env var (base64url), or a packaged key file. Keeping it
overridable lets a packaged build bake in the real production key while tests
inject an ephemeral one.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from . import crypto

_PUBKEY_ENV = "TROVE_LICENSE_PUBKEY"
_PUBKEY_FILE = Path(__file__).with_name("data") / "license_service_pub.txt"

VALID_TIERS = ("free", "paid")


class TokenError(Exception):
    """Raised when a token is malformed, unsigned-wrong, or fails a check."""


@dataclass(frozen=True)
class Entitlement:
    """A verified entitlement, decoded from a server-signed token."""

    account_id: str
    tier: str
    expiry: Optional[int]  # epoch seconds; None == no expiry
    machine_fingerprint: str
    activation_id: str
    issued_at: int

    @property
    def is_paid(self) -> bool:
        return self.tier == "paid"

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.expiry is None:
            return False
        return (now if now is not None else time.time()) >= self.expiry

    def seconds_remaining(self, now: Optional[float] = None) -> Optional[int]:
        """Seconds until expiry (``None`` == never expires, ``0`` == expired)."""
        if self.expiry is None:
            return None
        return max(0, int(self.expiry - (now if now is not None else time.time())))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "tier": self.tier,
            "expiry": self.expiry,
            "machine_fingerprint": self.machine_fingerprint,
            "activation_id": self.activation_id,
            "issued_at": self.issued_at,
        }


def _payload_bytes(payload: Dict[str, Any]) -> bytes:
    return crypto.canonical_bytes(payload)


def encode_token(payload: Dict[str, Any], private_seed: bytes) -> str:
    """Mint a signed token from ``payload`` (used by the service, and by tests)."""
    body = _payload_bytes(payload)
    sig = crypto.sign(private_seed, body)
    return f"{crypto.b64u_encode(body)}.{crypto.b64u_encode(sig)}"


def _resolve_public_key(public_key: Optional[bytes]) -> bytes:
    if public_key is not None:
        return public_key
    env = os.environ.get(_PUBKEY_ENV)
    if env:
        return crypto.b64u_decode(env)
    if _PUBKEY_FILE.exists():
        return crypto.b64u_decode(_PUBKEY_FILE.read_text(encoding="utf-8").strip())
    raise TokenError(
        "No license-service public key available (set TROVE_LICENSE_PUBKEY, "
        "pass public_key=..., or ship data/license_service_pub.txt)."
    )


def verify_token(
    token: str,
    *,
    public_key: Optional[bytes] = None,
    expected_account_id: Optional[str] = None,
    expected_fingerprint: Optional[str] = None,
    now: Optional[float] = None,
    check_expiry: bool = True,
) -> Entitlement:
    """Verify a token's signature and (optionally) its binding + expiry.

    Returns the decoded :class:`Entitlement`. Raises :class:`TokenError` on any
    failure: bad shape, bad signature, wrong account/machine, or expired. Pass
    ``check_expiry=False`` to decode an expired-but-genuine token (the
    entitlement layer uses this to apply an offline-grace window).
    """
    pub = _resolve_public_key(public_key)
    try:
        body_b64, sig_b64 = token.split(".")
        body = crypto.b64u_decode(body_b64)
        signature = crypto.b64u_decode(sig_b64)
    except (ValueError, Exception) as exc:  # noqa: BLE001
        raise TokenError("malformed token") from exc

    if not crypto.verify(pub, body, signature):
        raise TokenError("bad token signature")

    import json

    payload = json.loads(body.decode("utf-8"))
    try:
        ent = Entitlement(
            account_id=payload["account_id"],
            tier=payload["tier"],
            expiry=payload["expiry"],
            machine_fingerprint=payload["machine_fingerprint"],
            activation_id=payload["activation_id"],
            issued_at=payload["issued_at"],
        )
    except KeyError as exc:
        raise TokenError(f"token missing field {exc}") from exc

    if ent.tier not in VALID_TIERS:
        raise TokenError(f"unknown tier {ent.tier!r}")
    if expected_account_id is not None and ent.account_id != expected_account_id:
        raise TokenError("token account_id mismatch")
    if (
        expected_fingerprint is not None
        and ent.machine_fingerprint != expected_fingerprint
    ):
        raise TokenError("token bound to a different machine")
    if check_expiry and ent.is_expired(now):
        raise TokenError("token expired")
    return ent
