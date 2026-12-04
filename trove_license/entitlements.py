"""The clean entitlement API the recorder / UI will call (spec §4, Phase 1).

This is the single surface the rest of the app should touch. It fuses two
pieces of locally cached state:

* the last server-signed **entitlement token** (tier + expiry + machine binding), and
* the last **quota snapshot** returned by ``POST /session/start``.

and answers two questions:

* :meth:`EntitlementManager.entitlements` -- the full current picture, for the UI.
* :meth:`EntitlementManager.can_start_session` -- ``(allowed, reason, remaining)``,
  a fast *local* pre-check.

**Authority note:** the server is the source of truth for the free-tier count
(client counters are trivially reset -- spec §3, §5). ``can_start_session`` is an
advisory pre-flight so the UI can grey out a button without a round-trip; the
real gate is the service's ``/session/start`` response. For paid accounts the
signed token is authoritative locally, with an offline-grace window so the app
keeps working without connectivity (spec §7).
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

from . import fingerprint as _fp
from . import state, tokens
from .account import Account

# Free-tier shape (spec §0): 5 sessions / rolling 24h, each capped at 1 hour.
FREE_SESSION_LIMIT = 5
FREE_WINDOW_SECONDS = 24 * 60 * 60
MAX_SESSION_SECONDS = 60 * 60
# Offline grace for a paid token that can't phone home (spec §7: 7-14 days).
OFFLINE_GRACE_SECONDS = 7 * 24 * 60 * 60


class EntitlementManager:
    """Reads cached token + quota and answers entitlement questions locally."""

    def __init__(
        self,
        account: Account,
        *,
        public_key: Optional[bytes] = None,
        fingerprint: Optional[str] = None,
    ) -> None:
        self.account = account
        self._public_key = public_key
        self.fingerprint = fingerprint or _fp.machine_fingerprint()

    # --- cache access ------------------------------------------------------

    def _load(self) -> Dict[str, Any]:
        return state.load_state()

    def _cached_token(self) -> Optional[str]:
        return self._load().get("token")

    def _cached_quota(self) -> Optional[Dict[str, Any]]:
        return self._load().get("quota")

    def store_token(self, token: str) -> None:
        """Persist a freshly issued entitlement token (called after activate/status)."""
        data = self._load()
        data["token"] = token
        state.save_state(data)

    def store_quota(self, snapshot: Dict[str, Any]) -> None:
        """Persist a quota snapshot from a ``/session/start`` response."""
        data = self._load()
        snap = dict(snapshot)
        snap.setdefault("fetched_at", int(time.time()))
        data["quota"] = snap
        state.save_state(data)

    # --- token evaluation --------------------------------------------------

    def _verified_entitlement(
        self, now: Optional[float] = None
    ) -> Tuple[Optional[tokens.Entitlement], str]:
        """Return ``(entitlement_or_None, status)`` for the cached token.

        ``status`` is one of: ``none``, ``invalid``, ``active``, ``grace``,
        ``expired``.
        """
        token = self._cached_token()
        if not token:
            return None, "none"
        try:
            ent = tokens.verify_token(
                token,
                public_key=self._public_key,
                expected_account_id=self.account.account_id,
                expected_fingerprint=self.fingerprint,
                now=now,
                check_expiry=False,
            )
        except tokens.TokenError:
            return None, "invalid"

        if not ent.is_expired(now):
            return ent, "active"
        # Expired but genuine: honour the offline-grace window for paid tokens.
        now_ts = now if now is not None else time.time()
        if ent.is_paid and ent.expiry is not None and now_ts < ent.expiry + OFFLINE_GRACE_SECONDS:
            return ent, "grace"
        return ent, "expired"

    # --- public API --------------------------------------------------------

    def entitlements(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Full current entitlement picture (for the UI)."""
        ent, status = self._verified_entitlement(now)
        quota = self._cached_quota() or {}
        paid = status in ("active", "grace") and ent is not None and ent.is_paid
        if ent is not None and status in ("active", "grace"):
            tier = ent.tier
        else:
            tier = "free"
        return {
            "account_id": self.account.account_id,
            "machine_fingerprint": self.fingerprint,
            "tier": tier,
            "paid": paid,
            "token_status": status,
            "expiry": ent.expiry if ent is not None else None,
            "activation_id": ent.activation_id if ent is not None else None,
            "free_limit": FREE_SESSION_LIMIT,
            "free_remaining": quota.get("remaining"),
            "window_reset_at": quota.get("window_reset_at"),
            "max_session_seconds": quota.get("max_session_seconds", MAX_SESSION_SECONDS),
            "quota_fetched_at": quota.get("fetched_at"),
        }

    def can_start_session(
        self, now: Optional[float] = None
    ) -> Tuple[bool, str, Optional[int]]:
        """Advisory local pre-check: ``(allowed, reason, remaining)``.

        ``remaining`` is the known free-sessions-left, or ``None`` for paid /
        unknown. The authoritative decision is still ``POST /session/start``.
        """
        ent, status = self._verified_entitlement(now)
        if ent is not None and ent.is_paid and status == "active":
            return True, "paid", None
        if ent is not None and ent.is_paid and status == "grace":
            return True, "paid_offline_grace", None

        # Free tier (no paid token, or token invalid/expired past grace).
        quota = self._cached_quota()
        if not quota or quota.get("remaining") is None:
            # Never fetched / unknown: don't block the UI offline, but flag it.
            return True, "needs_server_confirmation", None

        remaining = int(quota["remaining"])
        reset_at = quota.get("window_reset_at")
        now_ts = now if now is not None else time.time()
        # If the window has rolled over since the snapshot, the server will have
        # refilled the quota -- treat as unknown rather than exhausted.
        if reset_at is not None and now_ts >= reset_at:
            return True, "window_rolled_needs_server", None
        if remaining > 0:
            return True, "free_quota", remaining
        return False, "free_quota_exhausted", 0
