"""Thin signed HTTP client for the license/metering service.

Wraps the four service endpoints (spec §5) with account-key request signing and
folds the responses back into the local cache so :class:`EntitlementManager`
stays current. Uses ``requests`` (already a project dependency); the transport
is pluggable so tests can drive it against an in-process ASGI app.

No business logic lives here -- the server is authoritative. This just signs,
sends, and caches.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Protocol

from . import signing
from .account import Account
from .entitlements import EntitlementManager
from . import fingerprint as _fp


class Transport(Protocol):
    """Minimal transport: send a signed request, return ``(status, json)``."""

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Dict[str, str],
        json: Optional[Dict[str, Any]],
    ) -> "tuple[int, Dict[str, Any]]":
        ...


class RequestsTransport:
    """Default transport backed by ``requests`` against a base URL."""

    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        import requests  # local import so the package imports without it

        self._requests = requests
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method, path, *, headers, json):
        resp = self._requests.request(
            method,
            self.base_url + path,
            headers=headers,
            json=json,
            timeout=self.timeout,
        )
        try:
            body = resp.json()
        except ValueError:
            body = {}
        return resp.status_code, body


class LicenseClient:
    """Signed client for the license service, wired to the local cache."""

    def __init__(
        self,
        account: Account,
        transport: Transport,
        *,
        manager: Optional[EntitlementManager] = None,
        fingerprint: Optional[str] = None,
    ) -> None:
        self.account = account
        self.transport = transport
        self.fingerprint = fingerprint or _fp.machine_fingerprint()
        self.manager = manager or EntitlementManager(
            account, fingerprint=self.fingerprint
        )

    def _call(
        self, method: str, path: str, body: Optional[Dict[str, Any]] = None
    ) -> "tuple[int, Dict[str, Any]]":
        headers, _ = signing.sign_request(
            self.account, method=method, path=path, body=body
        )
        return self.transport.request(method, path, headers=headers, json=body or {})

    # --- endpoints ---------------------------------------------------------

    def session_start(self) -> Dict[str, Any]:
        """``POST /session/start`` -- ask permission + get the quota snapshot."""
        status, body = self._call(
            "POST", "/session/start", {"machine_fingerprint": self.fingerprint}
        )
        if status == 200 and "remaining" in body:
            self.manager.store_quota(body)
        return body

    def session_heartbeat(self, session_id: str, elapsed_seconds: int) -> Dict[str, Any]:
        """``POST /session/heartbeat`` -- keep a session alive; server caps at 1h."""
        _, body = self._call(
            "POST",
            "/session/heartbeat",
            {"session_id": session_id, "elapsed_seconds": int(elapsed_seconds)},
        )
        return body

    def license_activate(self, *, voucher: Optional[str] = None) -> Dict[str, Any]:
        """``POST /license/activate`` -- bind this machine, receive a signed token.

        ``voucher`` is a placeholder for the later payments phase; the Phase 1
        service accepts activation without one only for already-paid accounts.
        """
        payload: Dict[str, Any] = {"machine_fingerprint": self.fingerprint}
        if voucher is not None:
            payload["voucher"] = voucher
        status, body = self._call("POST", "/license/activate", payload)
        if status == 200 and body.get("token"):
            self.manager.store_token(body["token"])
        return body

    def license_status(self) -> Dict[str, Any]:
        """``GET /license/status`` -- re-validate entitlements (periodic phone-home)."""
        status, body = self._call(
            "GET", "/license/status", {"machine_fingerprint": self.fingerprint}
        )
        if status == 200 and body.get("token"):
            self.manager.store_token(body["token"])
        return body
