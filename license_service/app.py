"""FastAPI license/metering service (spec §5, §7, §9).

Endpoints (all authenticated by an account-key signature -- see :mod:`auth`):

* ``POST /session/start``     -- rolling-window quota check; creates a session.
* ``POST /session/heartbeat`` -- keeps a session alive; 1h-cap backstop.
* ``POST /license/activate``  -- binds a machine, mints a signed entitlement token.
* ``GET  /license/status``    -- current entitlements as a fresh signed token.
* ``GET  /pubkey``            -- the service's verify-only public key (unsigned).

The service stores ZERO identifying data (see :mod:`store`): no model names, no
URLs, no recordings, no persistent IPs. Payments are a later phase; activation
here is gated by a dev/test voucher list (``$TROVE_SERVICE_VOUCHERS``) as a
placeholder the BTCPay/IPSP webhooks will replace.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
import uuid
from dataclasses import asdict
from typing import Any, Dict, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import text

from . import admin as admin_auth
from . import auth, payments, quota, tokens
from .config import Settings, get_settings
from .db import make_engine
from .logging_config import configure_logging, get_logger
from .models import (
    Entitlements,
    HeartbeatResp,
    LicenseResp,
    PublicKeyResp,
    SessionStartResp,
)
from .ratelimit import SlidingWindowLimiter
from .store import Store
from .web import STATIC_DIR, pages

# A Trove account id is an opaque 32-char lowercase hex handle (spec §4).
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
}


def _accepted_vouchers() -> set:
    raw = os.environ.get("TROVE_SERVICE_VOUCHERS", "")
    return {v.strip() for v in raw.split(",") if v.strip()}


def _mask_fp(fp: Optional[str]) -> Optional[str]:
    """Masked, log-safe form of an opaque device fingerprint: ``trove:ab12…7f90``.

    The fingerprint is already a salted hash (zero-PII); masking keeps even that
    out of any human-visible surface, matching ``trove_link.mask_account_id``."""
    if not fp:
        return None
    if len(fp) <= 12:
        return "trove:" + fp
    return f"trove:{fp[:4]}…{fp[-4:]}"


# Referral codes use an unambiguous alphabet (no I/L/O/0/1) so they are easy to
# read aloud and type. Random + unique -> opaque, zero-PII.
_REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_REFERRAL_CODE_RE = re.compile(r"^[A-Z2-9]{6,24}$")


def _gen_referral_code() -> str:
    return "".join(secrets.choice(_REF_ALPHABET) for _ in range(10))


def _activation_view(row: Dict[str, Any], *, current_fp: str = "") -> Dict[str, Any]:
    """Masked, UI-safe view of a device activation (no raw fingerprint leaves)."""
    return {
        "activation_id": row["activation_id"],
        "device_masked": _mask_fp(row["machine_fingerprint"]),
        "created_at": row["created_at"],
        "last_seen": row["last_seen"],
        "current": bool(current_fp) and row["machine_fingerprint"] == current_fp,
    }


async def _read_body(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def create_app(
    settings: Optional[Settings] = None,
    store: Optional[Store] = None,
    *,
    time_fn=None,
) -> FastAPI:
    """Build the app. Tests inject ``settings``/``store``/``time_fn``."""
    cfg = settings or get_settings()
    db = store or Store(make_engine(cfg.database_url, pool_size=cfg.db_pool_size, max_overflow=cfg.db_max_overflow))
    now_fn = time_fn or (lambda: int(time.time()))
    log = configure_logging(cfg.log_level, cfg.log_json)

    app = FastAPI(title="Trove License/Metering Service", version="0.1.0")
    app.state.settings = cfg
    app.state.store = db
    app.state.now_fn = now_fn
    app.state.vouchers = _accepted_vouchers()
    # In-memory rate limiters (high-load / abuse protection, spec §9.1). Keyed by
    # client IP (transient) and by account id; nothing persisted or logged.
    ip_limiter = SlidingWindowLimiter(cfg.rl_ip_max, cfg.rl_ip_window, now_fn=now_fn)
    account_limiter = SlidingWindowLimiter(cfg.rl_account_max, cfg.rl_account_window, now_fn=now_fn)
    app.state.ip_limiter = ip_limiter
    app.state.account_limiter = account_limiter

    def _client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    @app.middleware("http")
    async def _log_requests(request: Request, call_next):
        import time as _t

        # Per-IP flood protection (skip static assets + health probes).
        path = request.url.path
        if not (path.startswith("/static") or path == "/healthz"):
            allowed, retry = ip_limiter.hit(f"ip:{_client_ip(request)}")
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"error": "rate_limited", "reason": "ip_rate_limited"},
                    headers={"Retry-After": str(retry)},
                )
        start = _t.perf_counter()
        response = await call_next(request)
        # Zero-PII: log method/path/status/timing only -- never bodies/headers.
        get_logger().info(
            "request",
            extra={"extra": {
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "ms": round((_t.perf_counter() - start) * 1000, 2),
            }},
        )
        return response

    async def _authenticate(
        request: Request,
    ) -> Tuple[Optional[auth.AuthContext], Optional[Dict[str, Any]], Optional[JSONResponse]]:
        body = await _read_body(request)
        try:
            ctx = auth.verify_request(
                method=request.method,
                path=request.url.path,
                headers=request.headers,
                body=body,
                now=now_fn(),
                max_skew_seconds=cfg.request_max_skew_seconds,
            )
        except auth.AuthError as exc:
            return None, None, JSONResponse(
                status_code=401, content={"error": "unauthorized", "reason": exc.reason}
            )
        # Per-account rate limit (anti-abuse; a signed flood still costs nothing
        # beyond the window). Checked post-verify so it's keyed to a real account.
        allowed, retry = account_limiter.hit(f"acct:{ctx.account_id}")
        if not allowed:
            return None, None, JSONResponse(
                status_code=429,
                content={"error": "rate_limited", "reason": "account_rate_limited"},
                headers={"Retry-After": str(retry)},
            )
        # Register / bump last_seen on every authenticated call.
        db.upsert_account_seen(ctx.account_id, ctx.public_key_b64, now_fn())
        return ctx, body, None

    # --- health (for docker-compose healthcheck / load balancers) ---------
    @app.get("/healthz")
    async def healthz():
        try:
            with db.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return {"status": "ok", "db": "ok"}
        except Exception as exc:  # noqa: BLE001
            get_logger().error("healthcheck_db_failed", extra={"extra": {"err": str(exc)}})
            return JSONResponse(status_code=503, content={"status": "degraded", "db": "down"})

    # --- public key (unauthenticated: it's public by design) --------------
    @app.get("/pubkey", response_model=PublicKeyResp)
    async def pubkey() -> PublicKeyResp:
        return PublicKeyResp(public_key=cfg.public_key_b64)

    # --- session/start -----------------------------------------------------
    @app.post("/session/start", response_model=SessionStartResp)
    async def session_start(request: Request):
        ctx, _body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        acct = db.get_account(ctx.account_id)
        decision = quota.decide_start(db, acct, now=now, settings=cfg)
        session_id = None
        if decision.allowed:
            session_id = uuid.uuid4().hex
            db.create_session(session_id, ctx.account_id, now)
        return SessionStartResp(
            allowed=decision.allowed,
            reason=decision.reason,
            remaining=decision.remaining,
            limit=decision.limit,
            window_reset_at=decision.window_reset_at,
            max_session_seconds=decision.max_session_seconds,
            session_id=session_id,
        )

    # --- session/heartbeat -------------------------------------------------
    @app.post("/session/heartbeat", response_model=HeartbeatResp)
    async def session_heartbeat(request: Request):
        ctx, body, err = await _authenticate(request)
        if err is not None:
            return err
        session_id = body.get("session_id")
        client_elapsed = int(body.get("elapsed_seconds", 0) or 0)
        now = now_fn()
        sess = db.get_session(session_id) if session_id else None
        if sess is None or sess["account_id"] != ctx.account_id:
            return JSONResponse(
                status_code=404, content={"error": "unknown_session", "reason": "unknown_session"}
            )
        decision = quota.decide_heartbeat(
            sess, client_elapsed=client_elapsed, now=now, settings=cfg
        )
        if decision.should_stop:
            db.end_session(session_id, now, decision.reason)
        else:
            db.touch_session(session_id, now)
        return HeartbeatResp(
            ok=decision.ok,
            should_stop=decision.should_stop,
            reason=decision.reason,
            elapsed_seconds=decision.elapsed_seconds,
            seconds_left=decision.seconds_left,
            max_session_seconds=decision.max_session_seconds,
        )

    # --- license/activate --------------------------------------------------
    @app.post("/license/activate", response_model=LicenseResp)
    async def license_activate(request: Request):
        ctx, body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        fingerprint = str(body.get("machine_fingerprint", "")).strip()
        if not fingerprint:
            return JSONResponse(
                status_code=400, content={"error": "bad_request", "reason": "missing_fingerprint"}
            )
        acct = db.get_account(ctx.account_id)
        voucher = body.get("voucher")
        already_paid = (
            acct["tier"] == "paid" and acct["paid_expiry"] and now < acct["paid_expiry"]
        )

        if not already_paid:
            if voucher and voucher in app.state.vouchers:
                expiry = now + cfg.paid_term_seconds
                activation_id = uuid.uuid4().hex
                db.set_paid(
                    ctx.account_id,
                    paid_expiry=expiry,
                    activation_id=activation_id,
                    machine_fingerprint=fingerprint,
                )
                acct = db.get_account(ctx.account_id)
            else:
                # Phase 1: no payments yet -> nothing to activate.
                return JSONResponse(
                    status_code=402,
                    content={"error": "payment_required", "reason": "no_entitlement"},
                )

        # Multi-device binding (spec §6.2). Re-activating an already-bound device
        # reuses its slot; a brand-new device is rejected once the account is at
        # its max-device count, with a clear reason the UI turns into guidance.
        device = db.get_activation_by_fingerprint(ctx.account_id, fingerprint)
        if device is not None:
            db.touch_activation(ctx.account_id, fingerprint, now)
            activation_id = device["activation_id"]
        else:
            active = db.count_activations(ctx.account_id)
            if active >= cfg.max_activations:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "activation_limit_reached",
                        "reason": "activation_limit_reached",
                        "active_devices": active,
                        "max_activations": cfg.max_activations,
                    },
                )
            activation_id = uuid.uuid4().hex
            db.add_activation(activation_id, ctx.account_id, fingerprint, now)

        token = tokens.mint_entitlement(
            private_seed=cfg.private_seed,
            account_id=ctx.account_id,
            tier="paid",
            machine_fingerprint=fingerprint,
            activation_id=activation_id,
            expiry=acct["paid_expiry"],
            issued_at=now,
        )
        return LicenseResp(
            token=token,
            reason="activated",
            entitlements=Entitlements(
                account_id=ctx.account_id,
                tier="paid",
                expiry=acct["paid_expiry"],
                activation_id=activation_id,
                machine_fingerprint=fingerprint,
            ),
        )

    # --- license/deactivate -----------------------------------------------
    # Signed, account-scoped: release one of this account's device activations,
    # freeing a slot so another machine can activate. An account can only ever
    # deactivate its own devices (the delete is scoped to ctx.account_id).
    @app.post("/license/deactivate")
    async def license_deactivate(request: Request):
        ctx, body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        activation_id = str(body.get("activation_id", "")).strip() or None
        fingerprint = str(body.get("machine_fingerprint", "")).strip() or None
        if not activation_id and not fingerprint:
            return JSONResponse(
                status_code=400,
                content={"error": "bad_request", "reason": "missing_device"},
            )
        removed = db.remove_activation(
            ctx.account_id, activation_id=activation_id, fingerprint=fingerprint
        )
        if removed == 0:
            return JSONResponse(
                status_code=404,
                content={"error": "not_found", "reason": "unknown_device"},
            )
        remaining = db.count_activations(ctx.account_id)
        return {
            "ok": True,
            "removed": removed,
            "active_devices": remaining,
            "max_activations": cfg.max_activations,
            "free_slots": max(0, cfg.max_activations - remaining),
        }

    # ======================================================================
    #  Referral program (account growth ONLY, spec §6.2). An account can mint an
    #  opaque code; a NEW account redeeming it grants both a small bonus of free
    #  sessions. Zero-PII, idempotent (one redeem per account), self-referral
    #  blocked. This shares NO recordings or content of any kind -- it is purely
    #  an account-growth code.
    # ======================================================================
    @app.post("/referral/code")
    async def referral_code(request: Request):
        """Signed: return (minting on first call) this account's referral code."""
        ctx, _body, err = await _authenticate(request)
        if err is not None:
            return err
        try:
            code = db.get_or_create_referral_code(ctx.account_id, _gen_referral_code)
        except RuntimeError:
            return JSONResponse(
                status_code=503,
                content={"error": "unavailable", "reason": "code_allocation_failed"},
            )
        if code is None:
            return JSONResponse(
                status_code=404, content={"error": "not_found", "reason": "unknown_account"}
            )
        acct = db.get_account(ctx.account_id)
        return {
            "code": code,
            "referral_count": int((acct or {}).get("referral_count") or 0),
            "bonus_sessions": int((acct or {}).get("bonus_sessions") or 0),
            "referrer_bonus": cfg.referral_referrer_bonus,
            "redeem_bonus": cfg.referral_bonus_sessions,
        }

    @app.post("/referral/redeem")
    async def referral_redeem(request: Request):
        """Signed: redeem a referral code for this (ideally brand-new) account."""
        ctx, body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        code = str(body.get("code", "")).strip().upper()
        if not _REFERRAL_CODE_RE.match(code):
            return JSONResponse(
                status_code=400, content={"error": "bad_request", "reason": "invalid_code"}
            )
        result = db.redeem_referral(
            ctx.account_id,
            code,
            redeem_bonus=cfg.referral_bonus_sessions,
            referrer_bonus=cfg.referral_referrer_bonus,
            referrer_cap=cfg.referral_referrer_cap,
            now=now,
        )
        status = result.get("status")
        if status == "ok":
            acct = db.get_account(ctx.account_id)
            snap = quota.snapshot(db, acct, now=now, settings=cfg)
            return {
                "ok": True,
                "redeem_bonus": result.get("redeem_bonus", 0),
                "bonus_sessions": int((acct or {}).get("bonus_sessions") or 0),
                "new_limit": snap.limit,
            }
        reason_status = {
            "already_redeemed": 409,
            "invalid_code": 404,
            "self_referral": 400,
            "redeemer_missing": 404,
        }.get(status, 400)
        return JSONResponse(
            status_code=reason_status,
            content={"error": "referral", "reason": status or "redeem_failed"},
        )

    # --- license/status ----------------------------------------------------
    @app.get("/license/status", response_model=LicenseResp)
    async def license_status(request: Request):
        ctx, body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        fingerprint = str(body.get("machine_fingerprint", "")).strip()
        acct = db.get_account(ctx.account_id)
        is_paid = acct["tier"] == "paid" and acct["paid_expiry"] and now < acct["paid_expiry"]
        tier = "paid" if is_paid else "free"
        expiry = acct["paid_expiry"] if is_paid else None
        activation_id = acct["activation_id"] if is_paid else "status"
        bound_fp = fingerprint or (acct["machine_fingerprint"] or "")
        # A status token always expires (TTL) so the app re-validates; a paid
        # token's effective paid-through is carried in `expiry`.
        token = tokens.mint_entitlement(
            private_seed=cfg.private_seed,
            account_id=ctx.account_id,
            tier=tier,
            machine_fingerprint=bound_fp,
            activation_id=activation_id,
            expiry=expiry if is_paid else (now + cfg.token_ttl_seconds),
            issued_at=now,
        )
        return LicenseResp(
            token=token,
            reason="status",
            entitlements=Entitlements(
                account_id=ctx.account_id,
                tier=tier,
                expiry=expiry,
                activation_id=activation_id if is_paid else None,
                machine_fingerprint=bound_fp or None,
            ),
        )

    # --- account/overview (signed, read-only) ------------------------------
    # Powers the account status page: tier, entitlement and the live free-tier
    # quota, WITHOUT consuming a session (unlike /session/start).
    @app.get("/account/overview")
    async def account_overview(request: Request):
        ctx, _body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        acct = db.get_account(ctx.account_id)  # _authenticate upserted it
        snap = quota.snapshot(db, acct, now=now, settings=cfg)
        # Masked device list (spec §6.2). "current" marks the requesting machine
        # when it sent its fingerprint (the recorder does; the browser does not).
        current_fp = str(_body.get("machine_fingerprint", "")).strip() if _body else ""
        acts = db.list_activations(ctx.account_id)
        return {
            "account_id": ctx.account_id,
            "tier": snap.tier,
            "paid": snap.paid,
            "paid_expiry": snap.paid_expiry,
            "limit": snap.limit,
            "used": snap.used,
            "remaining": snap.remaining,
            "window_seconds": snap.window_seconds,
            "window_reset_at": snap.window_reset_at,
            "max_session_seconds": snap.max_session_seconds,
            "free_limit_override": snap.free_limit_override,
            "last_seen": acct["last_seen"],
            "activations": [_activation_view(a, current_fp=current_fp) for a in acts],
            "activation_count": len(acts),
            "max_activations": cfg.max_activations,
            # Referral program (read-only view; POST /referral/code mints a code).
            "referral_code": acct.get("referral_code"),
            "referred_by": acct.get("referred_by"),
            "referral_count": int(acct.get("referral_count") or 0),
            "bonus_sessions": int(acct.get("bonus_sessions") or 0),
            "referral_bonus_sessions": cfg.referral_bonus_sessions,
        }

    # ======================================================================
    #  Payments (crypto via self-hosted BTCPay, non-custodial) -- spec §7.
    #  Default OFF: with payments disabled the public pricing page stays
    #  "coming soon" and nothing is charged. One env var (TROVE_PAYMENTS_ENABLED)
    #  turns live checkout on once a real BTCPay server is provisioned.
    # ======================================================================
    btc = payments.BTCPayClient(cfg)

    def _grant_paid_for_invoice(invoice: dict, now: int) -> dict:
        """Grant the paid entitlement for a settled invoice and mint a token."""
        account_id = invoice["account_id"]
        acct = db.get_account(account_id)
        expiry = now + cfg.paid_term_seconds
        activation_id = uuid.uuid4().hex
        db.set_paid(
            account_id,
            paid_expiry=expiry,
            activation_id=activation_id,
            machine_fingerprint=(acct or {}).get("machine_fingerprint") or "btcpay",
        )
        tokens.mint_entitlement(
            private_seed=cfg.private_seed,
            account_id=account_id,
            tier="paid",
            machine_fingerprint=(acct or {}).get("machine_fingerprint") or "btcpay",
            activation_id=activation_id,
            expiry=expiry,
            issued_at=now,
        )
        return {"account_id": account_id, "paid_expiry": expiry}

    def _process_webhook(raw: bytes, sig_header) -> Tuple[int, dict]:
        """Verify a BTCPay webhook and, on InvoiceSettled, grant paid (idempotent)."""
        secret = payments.resolve_webhook_secret(cfg)
        if not payments.verify_signature(secret, raw, sig_header):
            return 401, {"error": "bad_signature", "reason": "webhook_signature_invalid"}
        event = payments.parse_event(raw)
        if not payments.is_settled(event):
            # Acknowledge other event types without acting (BTCPay retries on non-2xx).
            return 200, {"ok": True, "ignored": str(event.get("type", "unknown"))}
        invoice_id = payments.event_invoice_id(event)
        if not invoice_id:
            return 400, {"error": "bad_request", "reason": "missing_invoice_id"}
        invoice = db.get_invoice(invoice_id)
        if invoice is None:
            return 404, {"error": "not_found", "reason": "unknown_invoice"}
        now = now_fn()
        first = db.mark_invoice_settled(invoice_id, now)
        if not first:
            # Already granted: idempotent no-op, still a success for the sender.
            return 200, {"ok": True, "granted": False, "reason": "already_settled"}
        grant = _grant_paid_for_invoice(invoice, now)
        get_logger().info(
            "btcpay invoice settled, paid granted", extra={"event": "pay_granted"}
        )
        return 200, {"ok": True, "granted": True, **grant}

    @app.get("/version")
    async def version():
        """Public: the latest published app version + optional download URL.

        Single source of truth for the client update check (spec §11 auto-update).
        The recorder compares its own build version against this and surfaces a
        non-blocking "update available" notice; there is no silent auto-install.
        """
        # Optional release integrity fields for the client's auto-update manager:
        # a SHA256 of the download artifact (so a staged build can be verified
        # before it is ever applied) and a "mandatory" flag. Both are env-driven
        # and empty by default, so nothing changes until a real signed release is
        # published. Never a secret -- a checksum is public by nature.
        sha = (os.environ.get("TROVE_RELEASE_SHA256", "") or "").strip().lower() or None
        mandatory = os.environ.get("TROVE_RELEASE_MANDATORY", "0") in ("1", "true", "True", "yes", "on")
        return {
            "version": pages.APP_VERSION,
            "download_url": pages.DOWNLOAD_URL or None,
            "name": pages.BRAND_NAME,
            "sha256": sha,
            "mandatory": mandatory,
        }

    @app.get("/pay/config")
    async def pay_config():
        """Public: whether live checkout is on, and the plan price. Drives the
        pricing page's "coming soon" vs "subscribe" state."""
        return {
            "enabled": cfg.payments_enabled,
            "mode": cfg.btcpay_mode if cfg.payments_enabled else None,
            "price": cfg.plan_price,
            "currency": cfg.plan_currency,
            "plan": "monthly",
            "coming_soon": not cfg.payments_enabled,
        }

    @app.post("/pay/invoice")
    async def pay_invoice(request: Request):
        """Signed, account-tied: create a crypto invoice for the monthly plan."""
        if not cfg.payments_enabled:
            return JSONResponse(status_code=404, content={"error": "disabled", "reason": "payments_not_enabled"})
        ctx, _body, err = await _authenticate(request)
        if err is not None:
            return err
        now = now_fn()
        try:
            inv = btc.create_invoice(ctx.account_id, amount=cfg.plan_price, currency=cfg.plan_currency)
        except payments.PaymentError as exc:
            return JSONResponse(status_code=502, content={"error": "provider", "reason": str(exc)})
        if not inv.get("invoice_id"):
            return JSONResponse(status_code=502, content={"error": "provider", "reason": "no_invoice_id"})
        db.create_invoice(
            inv["invoice_id"], ctx.account_id,
            amount=str(inv.get("amount", cfg.plan_price)),
            currency=inv.get("currency", cfg.plan_currency), now=now,
        )
        return {
            "invoice_id": inv["invoice_id"],
            "checkout_link": inv.get("checkout_link"),
            "status": inv.get("status", "New"),
            "amount": inv.get("amount", cfg.plan_price),
            "currency": inv.get("currency", cfg.plan_currency),
            "mock": cfg.btcpay_mode == "mock",
        }

    @app.post("/pay/btcpay/webhook")
    async def pay_webhook(request: Request):
        """BTCPay posts here on invoice events. HMAC-verified, idempotent grant."""
        raw = await request.body()
        sig = request.headers.get("BTCPay-Sig") or request.headers.get("btcpay-sig")
        status, payload = _process_webhook(raw, sig)
        return JSONResponse(status_code=status, content=payload)

    @app.post("/pay/mock/settle")
    async def pay_mock_settle(request: Request):
        """Mock mode only: fire a correctly-signed InvoiceSettled webhook so the
        full invoice -> webhook -> entitlement path is testable with no funds."""
        if not (cfg.payments_enabled and cfg.btcpay_mode == "mock"):
            return JSONResponse(status_code=404, content={"error": "disabled", "reason": "not_mock_mode"})
        body = await _read_body(request)
        invoice_id = str(body.get("invoice_id", "")).strip()
        if not invoice_id:
            return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "missing_invoice_id"})
        raw = payments.build_settled_event(invoice_id, store_id=cfg.btcpay_store_id)
        sig = payments.sign_body(payments.resolve_webhook_secret(cfg), raw)
        status, payload = _process_webhook(raw, sig)
        return JSONResponse(status_code=status, content=payload)

    # ======================================================================
    #  Web UI (account-facing pages + admin console) and its static assets.
    #  Served from the same app so `devstack.py serve` brings up the API and
    #  both UIs together on :8900.
    # ======================================================================

    @app.get("/static/{name}")
    async def static_file(name: str):
        safe = os.path.basename(name)
        fp = STATIC_DIR / safe
        if safe != name or not fp.is_file():
            return JSONResponse(status_code=404, content={"error": "not_found"})
        ctype = _STATIC_TYPES.get(fp.suffix, "application/octet-stream")
        return Response(
            content=fp.read_bytes(),
            media_type=ctype,
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/", response_class=HTMLResponse)
    async def page_home():
        return HTMLResponse(pages.landing_page())

    @app.get("/account", response_class=HTMLResponse)
    async def page_account():
        return HTMLResponse(pages.account_page())

    @app.get("/upgrade", response_class=HTMLResponse)
    async def page_upgrade():
        return HTMLResponse(pages.upgrade_page())

    @app.get("/download", response_class=HTMLResponse)
    async def page_download():
        return HTMLResponse(pages.download_page())

    @app.get("/remote", response_class=HTMLResponse)
    async def page_remote():
        return HTMLResponse(pages.remote_page())

    @app.get("/admin", response_class=HTMLResponse)
    async def page_admin():
        return HTMLResponse(pages.admin_page())

    # ---------------------------------------------------------------- admin API
    # A separate trust domain: the shared admin token (see :mod:`admin`), NOT an
    # account keypair. Every handler guards first. The admin only ever sees
    # opaque account ids, tiers, entitlements and usage, never identities.

    def _admin_guard(request: Request) -> Optional[JSONResponse]:
        try:
            admin_auth.verify_admin(request.headers, cfg.admin_token)
        except admin_auth.AdminAuthError as exc:
            return JSONResponse(status_code=exc.status, content={"error": "admin_auth", "reason": exc.reason})
        return None

    def _bad_account_id(account_id: str) -> Optional[JSONResponse]:
        if not _ACCOUNT_ID_RE.match(account_id):
            return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "bad_account_id"})
        return None

    @app.get("/admin/api/stats")
    async def admin_stats(request: Request):
        guard = _admin_guard(request)
        if guard is not None:
            return guard
        now = now_fn()
        stats = db.admin_stats(now=now, window_seconds=cfg.free_window_seconds)
        stats["config"] = {
            "free_session_limit": cfg.free_session_limit,
            "free_window_seconds": cfg.free_window_seconds,
            "max_session_seconds": cfg.max_session_seconds,
            "paid_term_seconds": cfg.paid_term_seconds,
        }
        return stats

    def _decorate_account(row: Dict[str, Any], now: int) -> Dict[str, Any]:
        active = bool(row["tier"] == "paid" and row["paid_expiry"] and now < row["paid_expiry"])
        return {
            "account_id": row["account_id"],
            "tier": row["tier"],
            "active": active,
            "paid_expiry": row["paid_expiry"],
            "free_limit_override": row.get("free_limit_override"),
            "effective_limit": quota.free_limit_for(row, cfg),
            "created_at": row["created_at"],
            "last_seen": row["last_seen"],
            "sessions_in_window": row.get("sessions_in_window", 0),
            "sessions_total": row.get("sessions_total", 0),
        }

    @app.get("/admin/api/accounts")
    async def admin_list_accounts(
        request: Request, query: str = "", limit: int = 20, offset: int = 0
    ):
        guard = _admin_guard(request)
        if guard is not None:
            return guard
        now = now_fn()
        # account ids are hex; drop anything else so the LIKE prefix is safe.
        q = re.sub(r"[^0-9a-f]", "", (query or "").lower())[:32]
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        result = db.list_accounts(
            query=q or None, limit=limit, offset=offset,
            now=now, window_seconds=cfg.free_window_seconds,
        )
        return {
            "total": result["total"],
            "limit": limit,
            "offset": offset,
            "items": [_decorate_account(r, now) for r in result["items"]],
        }

    @app.get("/admin/api/accounts/{account_id}")
    async def admin_account_detail(request: Request, account_id: str):
        guard = _admin_guard(request)
        if guard is not None:
            return guard
        bad = _bad_account_id(account_id)
        if bad is not None:
            return bad
        acct = db.get_account(account_id)
        if acct is None:
            return JSONResponse(status_code=404, content={"error": "not_found", "reason": "unknown_account"})
        now = now_fn()
        snap = quota.snapshot(db, acct, now=now, settings=cfg)
        usage = db.account_usage(account_id, now=now, window_seconds=cfg.free_window_seconds)
        return {
            "account": {
                "account_id": acct["account_id"],
                "tier": acct["tier"],
                "paid_expiry": acct["paid_expiry"],
                "activation_id": acct["activation_id"],
                "free_limit_override": acct.get("free_limit_override"),
                "created_at": acct["created_at"],
                "last_seen": acct["last_seen"],
            },
            "snapshot": asdict(snap),
            "usage": usage,
            "recent_sessions": db.recent_sessions(account_id, limit=25),
            "activations": [_activation_view(a) for a in db.list_activations(account_id)],
            "max_activations": cfg.max_activations,
        }

    @app.post("/admin/api/accounts/{account_id}/subscription")
    async def admin_subscription(request: Request, account_id: str):
        guard = _admin_guard(request)
        if guard is not None:
            return guard
        bad = _bad_account_id(account_id)
        if bad is not None:
            return bad
        acct = db.get_account(account_id)
        if acct is None:
            return JSONResponse(status_code=404, content={"error": "not_found", "reason": "unknown_account"})
        body = await _read_body(request)
        action = str(body.get("action", "")).strip()
        now = now_fn()

        if action == "revoke":
            db.revoke_paid(account_id)
            return {"ok": True, "action": "revoke", "tier": "free"}

        if action in ("grant", "extend"):
            try:
                days = int(body.get("days", 0))
            except (TypeError, ValueError):
                days = 0
            if days <= 0:
                return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "bad_days"})
            if action == "grant":
                base = now
            else:  # extend from the later of now / current expiry
                base = max(now, int(acct["paid_expiry"] or now))
            expiry = base + days * 86400
            db.set_paid(
                account_id,
                paid_expiry=expiry,
                activation_id=acct["activation_id"] or uuid.uuid4().hex,
                machine_fingerprint=acct["machine_fingerprint"] or "admin-grant",
            )
            return {"ok": True, "action": action, "tier": "paid", "paid_expiry": expiry}

        return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "bad_action"})

    @app.post("/admin/api/accounts/{account_id}/quota")
    async def admin_quota(request: Request, account_id: str):
        guard = _admin_guard(request)
        if guard is not None:
            return guard
        bad = _bad_account_id(account_id)
        if bad is not None:
            return bad
        acct = db.get_account(account_id)
        if acct is None:
            return JSONResponse(status_code=404, content={"error": "not_found", "reason": "unknown_account"})
        body = await _read_body(request)
        action = str(body.get("action", "")).strip()
        now = now_fn()

        if action == "set_limit":
            try:
                value = int(body.get("limit"))
            except (TypeError, ValueError):
                return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "bad_limit"})
            if value < 0:
                return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "bad_limit"})
            db.set_free_limit_override(account_id, value)
            return {"ok": True, "action": "set_limit", "free_limit_override": value}

        if action == "clear_limit":
            db.set_free_limit_override(account_id, None)
            return {"ok": True, "action": "clear_limit", "free_limit_override": None}

        if action == "reset":
            removed = db.reset_quota_window(account_id, now - cfg.free_window_seconds)
            return {"ok": True, "action": "reset", "removed": removed}

        return JSONResponse(status_code=400, content={"error": "bad_request", "reason": "bad_action"})

    return app


# Run with:  uvicorn --factory license_service.app:create_app
# (factory form avoids creating the DB/keys at import time, which keeps tests --
# which import `create_app` and inject their own store -- side-effect free.)
