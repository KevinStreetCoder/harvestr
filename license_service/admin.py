"""Admin-console auth: a shared secret, separate from per-account signing.

The account API is authenticated by each account's own Ed25519 keypair (see
:mod:`auth`). The admin console is a *different* trust domain -- a single
operator secret, ``$TROVE_ADMIN_TOKEN`` -- so it never shares a credential with
any account. When the token is unset the whole admin surface is disabled, so a
service can't expose it by accident.

The admin never sees identities (there are none stored): it operates on opaque
``account_id``s, tiers, entitlements and session timestamps only (spec §4).
"""

from __future__ import annotations

import hmac
from typing import Mapping, Optional

# The header a browser/console sends the admin token in. Also accepted as
# ``Authorization: Bearer <token>`` for curl/CI convenience.
H_ADMIN = "x-trove-admin-token"


class AdminAuthError(Exception):
    """Raised when admin auth fails; ``status`` is the HTTP code to return."""

    def __init__(self, reason: str, status: int = 401) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _presented_token(headers: Mapping[str, str]) -> Optional[str]:
    lower = {k.lower(): v for k, v in headers.items()}
    tok = lower.get(H_ADMIN)
    if tok:
        return tok.strip()
    authz = lower.get("authorization", "")
    if authz.lower().startswith("bearer "):
        return authz[7:].strip()
    return None


def verify_admin(headers: Mapping[str, str], admin_token: str) -> None:
    """Raise :class:`AdminAuthError` unless the request carries the admin token.

    * no token configured -> 403 (admin disabled by design).
    * missing/empty header  -> 401.
    * wrong token           -> 401 (constant-time compare).
    """
    if not admin_token:
        raise AdminAuthError("admin_disabled", status=403)
    presented = _presented_token(headers)
    if not presented:
        raise AdminAuthError("missing_admin_token", status=401)
    if not hmac.compare_digest(presented, admin_token):
        raise AdminAuthError("bad_admin_token", status=401)
