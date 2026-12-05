"""Recorder <-> Trove account link (the "automated connection" layer).

This is the glue that makes the local recorder agent a *Trove* agent: on
startup it loads (or creates, on first run) an anonymous on-device account,
authenticates to the license service with that account's Ed25519 key, and keeps
the local entitlement picture current. Recording can then be gated on a
*server-authoritative* session (free tier: 5 sessions / rolling 24h, 1h cap),
while a paid account runs unlimited.

Design notes
------------
* **Anonymous + masked.** The account is a keypair + 24-word recovery phrase;
  nothing identifies a person. The recovery phrase and full account id never go
  to the UI or the logs -- callers get a masked id only (``mask_account_id``).
* **Authenticated.** Every call is Ed25519-signed by ``trove_license.signing``;
  the service recomputes the account id from the public key, so a request can
  only ever act on its own account.
* **Server is authoritative.** The local ``can_start_session`` check is advisory
  only; the real allow/deny is ``POST /session/start`` and the 1h cap is the
  heartbeat backstop. A patched local counter gains nothing (ARCHITECTURE.md).
* **Non-fatal.** If the license service is unreachable, the recorder must still
  run; the link degrades to "unknown" and (unless ``TROVE_ENFORCE=1``) does not
  block recording. We never crash the recorder over the license layer.

Environment
-----------
``TROVE_LICENSE_URL``   base URL of the license service (default
                        ``http://127.0.0.1:8900``).
``TROVE_STATE_DIR``     where the on-device account is stored (see
                        ``trove_license.state``); honoured transparently.
``TROVE_ENFORCE``       ``1`` to hard-gate recording on the server decision for
                        free accounts. Default off (operator convenience): the
                        link still authenticates and reports, but does not block.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, Optional

# The link must never take the recorder down. All heavy imports and network
# calls are guarded; a missing dependency simply disables the link.
try:  # pragma: no cover - import guard
    from trove_license.account import Account
    from trove_license.client import LicenseClient, RequestsTransport
    from trove_license.entitlements import EntitlementManager
    from trove_license import fingerprint as _fp
    _IMPORT_ERROR: Optional[str] = None
except Exception as exc:  # noqa: BLE001
    Account = None  # type: ignore
    LicenseClient = None  # type: ignore
    RequestsTransport = None  # type: ignore
    EntitlementManager = None  # type: ignore
    _fp = None  # type: ignore
    _IMPORT_ERROR = repr(exc)


DEFAULT_LICENSE_URL = "http://127.0.0.1:8900"
HEARTBEAT_INTERVAL_S = 30


def mask_account_id(account_id: Optional[str]) -> Optional[str]:
    """Masked, log-safe form of an account id: ``trove:ab12…7f90``.

    Never emit the full id or the recovery phrase anywhere a human (or a bug
    report / screenshot) can see it.
    """
    if not account_id:
        return None
    if len(account_id) <= 12:
        return "trove:" + account_id
    return f"trove:{account_id[:4]}…{account_id[-4:]}"


class RecorderLink:
    """Owns the on-device account and its authenticated link to the service."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        enforce: Optional[bool] = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.base_url = (base_url or os.environ.get("TROVE_LICENSE_URL")
                         or DEFAULT_LICENSE_URL).rstrip("/")
        env_enforce = (os.environ.get("TROVE_ENFORCE", "") or "").strip().lower()
        self.enforce = enforce if enforce is not None else env_enforce in ("1", "true", "yes", "on")
        self._now = now_fn

        self._lock = threading.RLock()
        self.available = _IMPORT_ERROR is None
        self.last_error: Optional[str] = _IMPORT_ERROR
        self.connected = False
        # True when an encrypted on-device account exists but is locked (no
        # passphrase yet). The link degrades to unavailable, never blocks
        # recording, and surfaces a locked state the UI can offer to unlock.
        self.locked = False
        self.last_overview: Dict[str, Any] = {}
        self.last_connect_at: Optional[float] = None

        self._account = None
        self._client = None
        self._manager = None
        self.fingerprint: Optional[str] = None

        # Active metered recording session (server-issued), if any.
        self._session_id: Optional[str] = None
        self._session_started_at: Optional[float] = None
        self._hb_thread: Optional[threading.Thread] = None
        self._hb_stop = threading.Event()
        self._stop_callback: Optional[Callable[[str], None]] = None

        # Last server-authoritative gate events, surfaced (masked) to the UI so
        # it can show a graceful upgrade prompt. A denied start (free quota
        # exhausted) and a cap stop (1h) are the two that matter.
        self.last_denied_reason: Optional[str] = None
        self.last_denied_at: Optional[float] = None
        self.last_stop_reason: Optional[str] = None
        self.last_stop_at: Optional[float] = None

        if self.available:
            self._bootstrap_account()

    # --- account bootstrap -------------------------------------------------

    def _bootstrap_account(self, passphrase: Optional[str] = None) -> None:
        try:
            if passphrase is not None and Account is not None:
                self._account = Account.load(passphrase)
                if self._account is None:  # no account yet -> create (plaintext)
                    self._account = Account.load_or_create()
            else:
                self._account = Account.load_or_create()
            self.fingerprint = _fp.machine_fingerprint()
            self._manager = EntitlementManager(self._account, fingerprint=self.fingerprint)
            transport = RequestsTransport(self.base_url, timeout=8.0)
            self._client = LicenseClient(
                self._account, transport, manager=self._manager, fingerprint=self.fingerprint
            )
            self.locked = False
        except Exception as exc:  # noqa: BLE001
            # An encrypted-but-locked account is a distinct, recoverable state:
            # do not treat it as a hard failure that could prompt re-creation.
            if type(exc).__name__ == "StateLocked":
                self.locked = True
                self.available = False
                self.last_error = "account_locked"
            else:
                self.available = False
                self.last_error = f"account_bootstrap_failed: {exc!r}"

    def unlock(self, passphrase: str) -> Dict[str, Any]:
        """Unlock an encrypted on-device account with its passphrase, then connect.

        Safe to call when not locked (it just re-bootstraps). Never raises; the
        result's ``locked``/``last_error`` report the outcome."""
        if _IMPORT_ERROR is not None:
            return self.status()
        with self._lock:
            self.available = True
            self.last_error = None
            self._bootstrap_account(passphrase=passphrase)
        if self.available and not self.locked:
            self.connect()
        return self.status()

    # --- the automated connection -----------------------------------------

    def connect(self) -> Dict[str, Any]:
        """Authenticate to the service and refresh the cached entitlement picture.

        This is the "automated connection": a signed ``GET /account/overview``
        that upserts the account server-side and pulls tier + quota, WITHOUT
        consuming a metered session. Safe to call repeatedly (e.g. on a timer).
        """
        if not self.available or self._client is None:
            return self.status()
        try:
            status_code, body = self._client._call(  # noqa: SLF001 - intentional reuse
                "GET", "/account/overview", {"machine_fingerprint": self.fingerprint}
            )
            if status_code == 200 and isinstance(body, dict) and body.get("account_id"):
                with self._lock:
                    self.connected = True
                    self.last_overview = body
                    self.last_connect_at = self._now()
                    self.last_error = None
                    # fold the quota snapshot into the local cache
                    if "remaining" in body and self._manager is not None:
                        try:
                            self._manager.store_quota(body)
                        except Exception:  # noqa: BLE001
                            pass
                # keep a long-lived entitlement token fresh too (best effort)
                try:
                    self._client.license_status()
                except Exception:  # noqa: BLE001
                    pass
            else:
                with self._lock:
                    self.connected = False
                    self.last_error = f"overview_http_{status_code}"
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.connected = False
                self.last_error = f"connect_failed: {exc!r}"
        return self.status()

    # --- status (masked, UI-safe) -----------------------------------------

    def status(self) -> Dict[str, Any]:
        with self._lock:
            acct_id = getattr(self._account, "account_id", None)
            ov = dict(self.last_overview)
            ent: Dict[str, Any] = {}
            if self._manager is not None:
                try:
                    ent = self._manager.entitlements()
                except Exception:  # noqa: BLE001
                    ent = {}
            tier = ov.get("tier") or ent.get("tier") or "unknown"
            paid = bool(ov.get("paid") if "paid" in ov else ent.get("paid"))
            return {
                "available": self.available,
                "connected": self.connected,
                "locked": self.locked,
                "enforce": self.enforce,
                "base_url": self.base_url,
                "account_masked": mask_account_id(acct_id),
                "fingerprint_masked": mask_account_id(self.fingerprint),
                "tier": tier,
                "paid": paid,
                "free_limit": ov.get("limit", ent.get("free_limit")),
                "free_remaining": ov.get("remaining", ent.get("free_remaining")),
                "window_reset_at": ov.get("window_reset_at", ent.get("window_reset_at")),
                "max_session_seconds": ov.get(
                    "max_session_seconds", ent.get("max_session_seconds")
                ),
                "paid_expiry": ov.get("paid_expiry", ent.get("expiry")),
                "recording_session_active": self._session_id is not None,
                "last_connect_at": self.last_connect_at,
                "last_error": self.last_error,
                "last_denied_reason": self.last_denied_reason,
                "last_denied_at": self.last_denied_at,
                "last_stop_reason": self.last_stop_reason,
                "last_stop_at": self.last_stop_at,
            }

    # --- recording gate ----------------------------------------------------

    def authorize_recording(self) -> Dict[str, Any]:
        """Ask the server whether recording may start; open a metered session.

        Returns ``{allowed, reason, remaining, session_id, max_session_seconds,
        enforced}``. When ``enforce`` is off, a server denial is reported but
        ``allowed`` is coerced to ``True`` so the operator is never blocked --
        the decision is still logged and surfaced in the UI.
        """
        if not self.available or self._client is None:
            return {"allowed": True, "reason": "link_unavailable", "enforced": False,
                    "session_id": None}
        try:
            body = self._client.session_start()
        except Exception as exc:  # noqa: BLE001
            # Network/service failure: do not block recording on the link.
            return {"allowed": not self.enforce, "reason": f"session_start_failed: {exc!r}",
                    "enforced": self.enforce, "session_id": None}
        allowed = bool(body.get("allowed"))
        with self._lock:
            if allowed and body.get("session_id"):
                self._session_id = body["session_id"]
                self._session_started_at = self._now()
                self._start_heartbeat()
            elif not allowed:
                # Record the server's denial (e.g. free_quota_exhausted) so the
                # UI can offer an upgrade. Never blocks here; the caller decides.
                self.last_denied_reason = body.get("reason") or "denied"
                self.last_denied_at = self._now()
        result = {
            "allowed": allowed if self.enforce else True,
            "server_allowed": allowed,
            "reason": body.get("reason"),
            "remaining": body.get("remaining"),
            "limit": body.get("limit"),
            "session_id": body.get("session_id"),
            "max_session_seconds": body.get("max_session_seconds"),
            "window_reset_at": body.get("window_reset_at"),
            "enforced": self.enforce,
        }
        return result

    def end_recording(self) -> None:
        """Close the active metered session (best effort) and stop heartbeats."""
        with self._lock:
            self._hb_stop.set()
            self._session_id = None
            self._session_started_at = None

    def set_stop_callback(self, cb: Optional[Callable[[str], None]]) -> None:
        """Register a callback invoked (with a reason) when the server says stop."""
        self._stop_callback = cb

    # --- heartbeat loop ----------------------------------------------------

    def _start_heartbeat(self) -> None:
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()
        t = threading.Thread(target=self._heartbeat_loop, name="trove-hb", daemon=True)
        self._hb_thread = t
        t.start()

    def _heartbeat_loop(self) -> None:
        while not self._hb_stop.wait(HEARTBEAT_INTERVAL_S):
            with self._lock:
                sid = self._session_id
                started = self._session_started_at
            if not sid or self._client is None:
                break
            elapsed = int(self._now() - (started or self._now()))
            try:
                body = self._client.session_heartbeat(sid, elapsed)
            except Exception:  # noqa: BLE001
                continue  # transient; try again next tick
            if body.get("should_stop"):
                reason = body.get("reason") or "server_stop"
                with self._lock:
                    self._session_id = None
                    self._session_started_at = None
                    self.last_stop_reason = reason
                    self.last_stop_at = self._now()
                if self.enforce and self._stop_callback is not None:
                    try:
                        self._stop_callback(reason)
                    except Exception:  # noqa: BLE001
                        pass
                break

    # --- paid activation ---------------------------------------------------

    def activate(self, voucher: Optional[str] = None) -> Dict[str, Any]:
        if not self.available or self._client is None:
            return {"ok": False, "reason": "link_unavailable"}
        try:
            body = self._client.license_activate(voucher=voucher)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"activate_failed: {exc!r}"}
        self.connect()
        return {"ok": bool(body.get("token")), **body}


# --- module-level singleton ------------------------------------------------

_LINK: Optional[RecorderLink] = None
_LINK_LOCK = threading.Lock()


def get_link() -> RecorderLink:
    """Return the process-wide :class:`RecorderLink`, creating it on first use."""
    global _LINK
    with _LINK_LOCK:
        if _LINK is None:
            _LINK = RecorderLink()
        return _LINK
