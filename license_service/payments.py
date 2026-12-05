"""Crypto payments (self-hosted BTCPay Server, non-custodial) -- spec §7.

The whole flow is: the app asks for an invoice -> we create one (BTCPay in
``real`` mode, or a local fake in ``mock`` mode) -> the buyer pays -> BTCPay
POSTs a signed ``InvoiceSettled`` webhook -> we verify the HMAC and grant the
paid entitlement. We never custody funds; BTCPay settles to the operator wallet.

Two modes, one code path:

* ``mock``  -- no external server. ``create_invoice`` returns a fake invoice and
  a local checkout URL; a correctly-signed ``InvoiceSettled`` webhook can be
  fired via ``/pay/mock/settle`` so the end-to-end path is testable with no
  funds and no BTCPay instance.
* ``real``  -- talks to the BTCPay Greenfield API using ``BTCPAY_URL`` /
  ``BTCPAY_API_KEY`` / ``BTCPAY_STORE_ID`` (never committed).

Secrets come only from the environment. In ``mock`` mode, if no webhook secret
is set, a non-sensitive dev constant is used so the signed path still exercises;
it never guards real money.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any, Dict, Optional, Tuple

# A fixed, NON-SECRET dev value used only in mock mode when no webhook secret is
# configured. Mock mode never moves real funds, so this guards nothing of value.
MOCK_WEBHOOK_SECRET = "trove-mock-webhook-secret"

SETTLED_EVENT_TYPES = {"InvoiceSettled", "InvoicePaymentSettled"}


class PaymentError(Exception):
    """Raised when a payment operation cannot be completed."""


def resolve_webhook_secret(cfg) -> str:
    """The webhook secret to sign/verify with (env, or the mock dev fallback)."""
    if cfg.btcpay_webhook_secret:
        return cfg.btcpay_webhook_secret
    if cfg.btcpay_mode == "mock":
        return MOCK_WEBHOOK_SECRET
    return ""  # real mode with no secret -> verification will fail closed


def sign_body(secret: str, raw_body: bytes) -> str:
    """BTCPay-style signature header value: ``sha256=<hex hmac>``."""
    mac = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return "sha256=" + mac


def verify_signature(secret: str, raw_body: bytes, sig_header: Optional[str]) -> bool:
    """Constant-time check of a BTCPay webhook signature. Fails closed."""
    if not secret or not sig_header:
        return False
    expected = sign_body(secret, raw_body)
    # Accept a bare hex digest too, in case a sender omits the "sha256=" prefix.
    candidates = [sig_header.strip()]
    if not sig_header.startswith("sha256="):
        candidates.append("sha256=" + sig_header.strip())
    return any(hmac.compare_digest(expected, c) for c in candidates)


def build_settled_event(invoice_id: str, *, store_id: str = "") -> bytes:
    """A minimal BTCPay ``InvoiceSettled`` webhook body (raw JSON bytes)."""
    payload = {
        "deliveryId": uuid.uuid4().hex,
        "webhookId": "trove",
        "type": "InvoiceSettled",
        "timestamp": 0,
        "storeId": store_id,
        "invoiceId": invoice_id,
    }
    # Separators chosen so the bytes we sign are exactly the bytes we return.
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def parse_event(raw_body: bytes) -> Dict[str, Any]:
    try:
        data = json.loads(raw_body or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class BTCPayClient:
    """Create invoices in either mock or real mode."""

    def __init__(self, cfg) -> None:
        self.mode = cfg.btcpay_mode
        self.url = cfg.btcpay_url.rstrip("/")
        self.api_key = cfg.btcpay_api_key
        self.store_id = cfg.btcpay_store_id

    def create_invoice(
        self, account_id: str, *, amount: str, currency: str
    ) -> Dict[str, Any]:
        """Return ``{invoice_id, checkout_link, status, amount, currency}``."""
        if self.mode == "mock":
            invoice_id = "mock_" + uuid.uuid4().hex
            return {
                "invoice_id": invoice_id,
                "checkout_link": f"/pay/checkout/{invoice_id}",
                "status": "New",
                "amount": amount,
                "currency": currency,
            }
        # real mode: BTCPay Greenfield create-invoice
        if not (self.url and self.api_key and self.store_id):
            raise PaymentError("btcpay_not_configured")
        import requests  # local import so the package imports without it

        resp = requests.post(
            f"{self.url}/api/v1/stores/{self.store_id}/invoices",
            headers={
                "Authorization": f"token {self.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "amount": str(amount),
                "currency": currency,
                "metadata": {"accountId": account_id, "plan": "monthly"},
            },
            timeout=15.0,
        )
        if resp.status_code not in (200, 201):
            raise PaymentError(f"btcpay_http_{resp.status_code}")
        body = resp.json()
        return {
            "invoice_id": body.get("id"),
            "checkout_link": body.get("checkoutLink"),
            "status": body.get("status", "New"),
            "amount": amount,
            "currency": currency,
        }


def event_invoice_id(event: Dict[str, Any]) -> Optional[str]:
    """Pull the invoice id from a BTCPay webhook event (greenfield: invoiceId)."""
    return event.get("invoiceId") or event.get("invoice_id") or event.get("invoice")


def is_settled(event: Dict[str, Any]) -> bool:
    return str(event.get("type", "")) in SETTLED_EVENT_TYPES
