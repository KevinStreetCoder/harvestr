"""Trove local licensing package (app side).

Phase 1 of the commercialization plan: the anonymous-account + entitlement
foundation that runs on the *user's* machine. It owns:

* a locally generated anonymous **account** (Ed25519 keypair + recovery phrase),
* a stable, non-identifying **machine fingerprint**,
* a **signed-request** helper for calling the license service,
* a verify-only **entitlement-token** checker (embeds the service public key), and
* a clean **entitlement API** (:class:`EntitlementManager`) for the recorder / UI.

It never mints licenses, never holds the service private key, and never touches
media or model data. See ``trove_license/README`` in the repo README for the
architecture and how the app and service talk.

Quick start::

    from trove_license import Account, EntitlementManager, LicenseClient, RequestsTransport

    account = Account.load_or_create()          # first run generates + persists
    client = LicenseClient(account, RequestsTransport("https://license.example"))
    client.session_start()                       # refresh quota from the server
    allowed, reason, remaining = client.manager.can_start_session()
"""

from __future__ import annotations

from .account import Account
from .client import LicenseClient, RequestsTransport, Transport
from .entitlements import (
    EntitlementManager,
    FREE_SESSION_LIMIT,
    FREE_WINDOW_SECONDS,
    MAX_SESSION_SECONDS,
    OFFLINE_GRACE_SECONDS,
)
from .fingerprint import machine_fingerprint
from .preferences import DEFAULTS as PREFERENCE_DEFAULTS, Preferences
from .tokens import Entitlement, TokenError, verify_token
from . import mnemonic

__all__ = [
    "Account",
    "EntitlementManager",
    "LicenseClient",
    "RequestsTransport",
    "Transport",
    "Entitlement",
    "TokenError",
    "verify_token",
    "machine_fingerprint",
    "mnemonic",
    "Preferences",
    "PREFERENCE_DEFAULTS",
    "FREE_SESSION_LIMIT",
    "FREE_WINDOW_SECONDS",
    "MAX_SESSION_SECONDS",
    "OFFLINE_GRACE_SECONDS",
]

__version__ = "0.1.0"
