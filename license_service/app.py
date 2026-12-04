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
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from . import auth, quota, tokens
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
from .store import Store


def _accepted_vouchers() -> set:
    raw = os.environ.get("TROVE_SERVICE_VOUCHERS", "")
    return {v.strip() for v in raw.split(",") if v.strip()}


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

    @app.middleware("http")
    async def _log_requests(request: Request, call_next):
        import time as _t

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

        token = tokens.mint_entitlement(
            private_seed=cfg.private_seed,
            account_id=ctx.account_id,
            tier="paid",
            machine_fingerprint=fingerprint,
            activation_id=acct["activation_id"],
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
                activation_id=acct["activation_id"],
                machine_fingerprint=fingerprint,
            ),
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

    return app


# Run with:  uvicorn --factory license_service.app:create_app
# (factory form avoids creating the DB/keys at import time, which keeps tests --
# which import `create_app` and inject their own store -- side-effect free.)
