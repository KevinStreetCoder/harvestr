"""Zero-PII metering store (PostgreSQL via SQLAlchemy Core).

Stores only what spec §5 permits: ``account_id -> {tier, entitlements, rolling
usage, last_seen}``. No model names, URLs, recordings, or client IPs. The
``public_key`` is a random Ed25519 point and ``machine_fingerprint`` is a salted
hash -- neither identifies a person.

Usage is metered as rows in ``sessions`` (timestamps + an opaque id), so a
rolling-window count is a single ``COUNT(*) WHERE started_at >= now - window``.

Methods return plain ``dict`` rows (or ``None``) so the callers
(``quota``/``app``) stay storage-agnostic.
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from .db import accounts, activations, invoices, sessions


def _row_to_dict(row) -> Optional[dict]:
    return dict(row._mapping) if row is not None else None


class Store:
    """Thin, connection-pooled wrapper over the metering tables."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def close(self) -> None:
        self.engine.dispose()

    # --- accounts ----------------------------------------------------------

    def upsert_account_seen(self, account_id: str, public_key_b64: str, now: int) -> dict:
        """Register the account if new, bump ``last_seen``, return the row."""
        stmt = pg_insert(accounts).values(
            account_id=account_id,
            public_key=public_key_b64,
            tier="free",
            created_at=now,
            last_seen=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[accounts.c.account_id],
            set_={"last_seen": stmt.excluded.last_seen},
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)
            row = conn.execute(
                select(accounts).where(accounts.c.account_id == account_id)
            ).first()
        return _row_to_dict(row)

    def get_account(self, account_id: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(accounts).where(accounts.c.account_id == account_id)
            ).first()
        return _row_to_dict(row)

    def set_paid(
        self,
        account_id: str,
        *,
        paid_expiry: int,
        activation_id: str,
        machine_fingerprint: str,
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                accounts.update()
                .where(accounts.c.account_id == account_id)
                .values(
                    tier="paid",
                    paid_expiry=paid_expiry,
                    activation_id=activation_id,
                    machine_fingerprint=machine_fingerprint,
                )
            )

    # --- device activations (multi-device, spec §6.2) ---------------------
    # A paid account may bind up to N machines. Each row is opaque (an issued
    # activation id + a salted fingerprint hash); nothing identifies a person.

    def list_activations(self, account_id: str) -> list:
        """Active devices for an account, oldest first (plain dict rows)."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(activations)
                .where(activations.c.account_id == account_id)
                .order_by(activations.c.created_at.asc())
            ).all()
        return [dict(r._mapping) for r in rows]

    def count_activations(self, account_id: str) -> int:
        with self.engine.connect() as conn:
            n = conn.execute(
                select(func.count())
                .select_from(activations)
                .where(activations.c.account_id == account_id)
            ).scalar_one()
        return int(n)

    def get_activation_by_fingerprint(self, account_id: str, fingerprint: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(activations).where(
                    activations.c.account_id == account_id,
                    activations.c.machine_fingerprint == fingerprint,
                )
            ).first()
        return _row_to_dict(row)

    def touch_activation(self, account_id: str, fingerprint: str, now: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                activations.update()
                .where(
                    activations.c.account_id == account_id,
                    activations.c.machine_fingerprint == fingerprint,
                )
                .values(last_seen=now)
            )

    def add_activation(
        self, activation_id: str, account_id: str, fingerprint: str, now: int
    ) -> dict:
        """Insert a new device activation (caller enforces the max-device guard)."""
        with self.engine.begin() as conn:
            conn.execute(
                activations.insert().values(
                    activation_id=activation_id,
                    account_id=account_id,
                    machine_fingerprint=fingerprint,
                    created_at=now,
                    last_seen=now,
                )
            )
            row = conn.execute(
                select(activations).where(activations.c.activation_id == activation_id)
            ).first()
        return _row_to_dict(row)

    def remove_activation(
        self,
        account_id: str,
        *,
        activation_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
    ) -> int:
        """Delete one of this account's device activations (frees a slot).

        Scoped to ``account_id`` so an account can only ever deactivate its own
        devices. Returns the number of rows removed (0 if no match)."""
        if not activation_id and not fingerprint:
            return 0
        cond = [activations.c.account_id == account_id]
        if activation_id:
            cond.append(activations.c.activation_id == activation_id)
        if fingerprint:
            cond.append(activations.c.machine_fingerprint == fingerprint)
        with self.engine.begin() as conn:
            result = conn.execute(activations.delete().where(*cond))
        return int(result.rowcount or 0)

    def clear_activations(self, account_id: str) -> int:
        with self.engine.begin() as conn:
            result = conn.execute(
                activations.delete().where(activations.c.account_id == account_id)
            )
        return int(result.rowcount or 0)

    # --- referral program (account growth, spec §6.2) ---------------------
    # Codes are opaque and random; redemptions grant bonus free sessions only.
    # Nothing here touches recordings or any content -- it is purely an
    # account-growth code, and stays zero-PII (random codes + integer counters).

    def get_or_create_referral_code(self, account_id: str, gen) -> Optional[str]:
        """Return this account's referral code, generating a unique one if absent.

        ``gen`` is a no-arg callable returning a candidate code; we retry on the
        rare collision. Returns None if the account does not exist."""
        with self.engine.begin() as conn:
            row = conn.execute(
                select(accounts.c.referral_code).where(accounts.c.account_id == account_id)
            ).first()
            if row is None:
                return None
            if row[0]:
                return row[0]
            for _ in range(10):
                code = gen()
                clash = conn.execute(
                    select(accounts.c.account_id).where(accounts.c.referral_code == code)
                ).first()
                if clash is not None:
                    continue
                conn.execute(
                    accounts.update()
                    .where(accounts.c.account_id == account_id)
                    .values(referral_code=code)
                )
                return code
        raise RuntimeError("could not allocate a unique referral code")

    def redeem_referral(
        self,
        redeemer_id: str,
        code: str,
        *,
        redeem_bonus: int,
        referrer_bonus: int,
        referrer_cap: int,
        now: int,
    ) -> dict:
        """Redeem a referral code for ``redeemer_id`` (atomic, idempotent).

        Guards (all server-side): one redeem per account ever (``referred_by`` is
        set once), self-referral blocked, unknown code rejected. On success grants
        the redeemer ``redeem_bonus`` bonus sessions and the referrer
        ``referrer_bonus`` (until the referrer hits ``referrer_cap`` redemptions).
        Returns a ``{status: ...}`` dict the caller maps to an HTTP response."""
        code = (code or "").strip().upper()
        if not code:
            return {"status": "invalid_code"}
        with self.engine.begin() as conn:
            redeemer = conn.execute(
                select(accounts).where(accounts.c.account_id == redeemer_id)
            ).first()
            if redeemer is None:
                return {"status": "redeemer_missing"}
            redeemer = dict(redeemer._mapping)
            if redeemer.get("referred_by"):
                return {"status": "already_redeemed", "referred_by": redeemer["referred_by"]}
            ref = conn.execute(
                select(accounts).where(accounts.c.referral_code == code)
            ).first()
            if ref is None:
                return {"status": "invalid_code"}
            ref = dict(ref._mapping)
            if ref["account_id"] == redeemer_id:
                return {"status": "self_referral"}
            # Set referred_by only if still NULL -- the idempotency guard against a
            # concurrent double-redeem (mirrors the invoice grant guard).
            res = conn.execute(
                accounts.update()
                .where(
                    accounts.c.account_id == redeemer_id,
                    accounts.c.referred_by.is_(None),
                )
                .values(
                    referred_by=code,
                    bonus_sessions=accounts.c.bonus_sessions + int(redeem_bonus),
                )
            )
            if int(res.rowcount or 0) != 1:
                return {"status": "already_redeemed"}
            granted_ref = 0
            if int(ref.get("referral_count") or 0) < int(referrer_cap):
                conn.execute(
                    accounts.update()
                    .where(accounts.c.account_id == ref["account_id"])
                    .values(
                        bonus_sessions=accounts.c.bonus_sessions + int(referrer_bonus),
                        referral_count=accounts.c.referral_count + 1,
                    )
                )
                granted_ref = int(referrer_bonus)
            else:
                conn.execute(
                    accounts.update()
                    .where(accounts.c.account_id == ref["account_id"])
                    .values(referral_count=accounts.c.referral_count + 1)
                )
            return {
                "status": "ok",
                "redeem_bonus": int(redeem_bonus),
                "referrer_bonus": granted_ref,
            }

    # --- sessions / rolling window ----------------------------------------

    def count_sessions_in_window(self, account_id: str, window_start: int) -> int:
        with self.engine.connect() as conn:
            n = conn.execute(
                select(func.count())
                .select_from(sessions)
                .where(
                    sessions.c.account_id == account_id,
                    sessions.c.started_at >= window_start,
                )
            ).scalar_one()
        return int(n)

    def oldest_session_started_at(self, account_id: str, window_start: int) -> Optional[int]:
        with self.engine.connect() as conn:
            val = conn.execute(
                select(func.min(sessions.c.started_at)).where(
                    sessions.c.account_id == account_id,
                    sessions.c.started_at >= window_start,
                )
            ).scalar_one()
        return None if val is None else int(val)

    def create_session(self, session_id: str, account_id: str, now: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                sessions.insert().values(
                    session_id=session_id,
                    account_id=account_id,
                    started_at=now,
                    last_heartbeat=now,
                )
            )

    def get_session(self, session_id: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(sessions).where(sessions.c.session_id == session_id)
            ).first()
        return _row_to_dict(row)

    def touch_session(self, session_id: str, now: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                sessions.update()
                .where(sessions.c.session_id == session_id)
                .values(last_heartbeat=now)
            )

    def end_session(self, session_id: str, now: int, reason: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                sessions.update()
                .where(
                    sessions.c.session_id == session_id,
                    sessions.c.ended_at.is_(None),
                )
                .values(ended_at=now, stop_reason=reason)
            )

    # --- admin: read models -----------------------------------------------
    # These power the admin console. They touch only the opaque account_id,
    # tier/entitlement fields and session timestamps -- never an identity
    # (there is none stored), so the admin surface stays zero-PII (spec §4).

    def account_exists(self, account_id: str) -> bool:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(accounts.c.account_id).where(accounts.c.account_id == account_id)
            ).first()
        return row is not None

    def admin_stats(self, *, now: int, window_seconds: int) -> dict:
        """Aggregate headline metrics for the dashboard."""
        window_start = now - window_seconds
        day_start = now - 24 * 3600
        with self.engine.connect() as conn:
            total_accounts = conn.execute(
                select(func.count()).select_from(accounts)
            ).scalar_one()
            # A paid account is "active" only while its term is unexpired.
            active_paid = conn.execute(
                select(func.count()).select_from(accounts).where(
                    accounts.c.tier == "paid",
                    accounts.c.paid_expiry.isnot(None),
                    accounts.c.paid_expiry > now,
                )
            ).scalar_one()
            # Lapsed = tier still "paid" on the row but the term has run out.
            lapsed_paid = conn.execute(
                select(func.count()).select_from(accounts).where(
                    accounts.c.tier == "paid",
                    and_(
                        accounts.c.paid_expiry.isnot(None),
                        accounts.c.paid_expiry <= now,
                    ),
                )
            ).scalar_one()
            total_sessions = conn.execute(
                select(func.count()).select_from(sessions)
            ).scalar_one()
            sessions_window = conn.execute(
                select(func.count()).select_from(sessions).where(
                    sessions.c.started_at >= window_start
                )
            ).scalar_one()
            sessions_24h = conn.execute(
                select(func.count()).select_from(sessions).where(
                    sessions.c.started_at >= day_start
                )
            ).scalar_one()
            open_sessions = conn.execute(
                select(func.count()).select_from(sessions).where(
                    sessions.c.ended_at.is_(None)
                )
            ).scalar_one()
            seen_24h = conn.execute(
                select(func.count()).select_from(accounts).where(
                    accounts.c.last_seen >= day_start
                )
            ).scalar_one()
            # Hourly session starts over the last 24h, for the dashboard chart.
            buckets = [0] * 24
            rows = conn.execute(
                select(sessions.c.started_at).where(sessions.c.started_at >= day_start)
            ).all()
            for (started,) in rows:
                idx = int((started - day_start) // 3600)
                if 0 <= idx < 24:
                    buckets[idx] += 1
        active_free = int(total_accounts) - int(active_paid) - int(lapsed_paid)
        return {
            "total_accounts": int(total_accounts),
            "active_paid": int(active_paid),
            "lapsed_paid": int(lapsed_paid),
            "active_free": int(active_free),
            "seen_last_24h": int(seen_24h),
            "total_sessions": int(total_sessions),
            "sessions_in_window": int(sessions_window),
            "sessions_last_24h": int(sessions_24h),
            "open_sessions": int(open_sessions),
            "sessions_hourly_24h": buckets,
        }

    def list_accounts(
        self,
        *,
        query: Optional[str],
        limit: int,
        offset: int,
        now: int,
        window_seconds: int,
    ) -> dict:
        """Return a page of accounts (opaque ids) with per-account usage."""
        window_start = now - window_seconds
        in_window = (
            select(
                sessions.c.account_id.label("aid"),
                func.count().label("cnt"),
            )
            .where(sessions.c.started_at >= window_start)
            .group_by(sessions.c.account_id)
            .subquery()
        )
        totals = (
            select(
                sessions.c.account_id.label("aid"),
                func.count().label("cnt"),
            )
            .group_by(sessions.c.account_id)
            .subquery()
        )
        joined = accounts.outerjoin(
            in_window, accounts.c.account_id == in_window.c.aid
        ).outerjoin(totals, accounts.c.account_id == totals.c.aid)
        stmt = (
            select(
                accounts,
                func.coalesce(in_window.c.cnt, 0).label("sessions_in_window"),
                func.coalesce(totals.c.cnt, 0).label("sessions_total"),
            )
            .select_from(joined)
        )
        count_stmt = select(func.count()).select_from(accounts)
        if query:
            cond = accounts.c.account_id.like(f"{query}%")
            stmt = stmt.where(cond)
            count_stmt = count_stmt.where(cond)
        stmt = stmt.order_by(accounts.c.last_seen.desc()).limit(limit).offset(offset)
        with self.engine.connect() as conn:
            total = conn.execute(count_stmt).scalar_one()
            rows = conn.execute(stmt).all()
        items = [dict(r._mapping) for r in rows]
        return {"total": int(total), "items": items}

    def recent_sessions(self, account_id: str, limit: int = 25) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(sessions)
                .where(sessions.c.account_id == account_id)
                .order_by(sessions.c.started_at.desc())
                .limit(limit)
            ).all()
        return [dict(r._mapping) for r in rows]

    def account_usage(self, account_id: str, *, now: int, window_seconds: int) -> dict:
        window_start = now - window_seconds
        with self.engine.connect() as conn:
            in_window = conn.execute(
                select(func.count())
                .select_from(sessions)
                .where(
                    sessions.c.account_id == account_id,
                    sessions.c.started_at >= window_start,
                )
            ).scalar_one()
            total = conn.execute(
                select(func.count())
                .select_from(sessions)
                .where(sessions.c.account_id == account_id)
            ).scalar_one()
            open_now = conn.execute(
                select(func.count())
                .select_from(sessions)
                .where(
                    sessions.c.account_id == account_id,
                    sessions.c.ended_at.is_(None),
                )
            ).scalar_one()
        return {
            "sessions_in_window": int(in_window),
            "sessions_total": int(total),
            "open_sessions": int(open_now),
        }

    # --- admin: subscription + quota mutations ----------------------------

    def revoke_paid(self, account_id: str) -> None:
        """Drop an account back to the free tier, clearing its entitlement.

        Device activations are a paid-tier binding, so they are cleared too: a
        re-subscribed account starts fresh with its full device allowance."""
        with self.engine.begin() as conn:
            conn.execute(
                accounts.update()
                .where(accounts.c.account_id == account_id)
                .values(
                    tier="free",
                    paid_expiry=None,
                    activation_id=None,
                    machine_fingerprint=None,
                )
            )
            conn.execute(
                activations.delete().where(activations.c.account_id == account_id)
            )

    def set_paid_expiry(self, account_id: str, *, paid_expiry: int) -> None:
        """Set/extend a paid term's expiry (keeps the account on the paid tier)."""
        with self.engine.begin() as conn:
            conn.execute(
                accounts.update()
                .where(accounts.c.account_id == account_id)
                .values(tier="paid", paid_expiry=paid_expiry)
            )

    def set_free_limit_override(self, account_id: str, value: Optional[int]) -> None:
        """Override (or clear, with ``None``) this account's free session limit."""
        with self.engine.begin() as conn:
            conn.execute(
                accounts.update()
                .where(accounts.c.account_id == account_id)
                .values(free_limit_override=value)
            )

    def reset_quota_window(self, account_id: str, window_start: int) -> int:
        """Delete this account's in-window session rows (frees every slot).

        Returns the number of rows removed. This is how the admin "resets" a
        free account's rolling-window usage -- the window count is authoritative,
        so removing the in-window rows restores the full allowance.
        """
        with self.engine.begin() as conn:
            result = conn.execute(
                sessions.delete().where(
                    sessions.c.account_id == account_id,
                    sessions.c.started_at >= window_start,
                )
            )
        return int(result.rowcount or 0)

    # --- payments: crypto (BTCPay) invoices --------------------------------

    def create_invoice(
        self, invoice_id: str, account_id: str, *, amount: str, currency: str, now: int
    ) -> dict:
        """Record a newly-created invoice (idempotent on the primary key)."""
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(invoices).where(invoices.c.invoice_id == invoice_id)
            ).first()
            if existing is None:
                conn.execute(
                    invoices.insert().values(
                        invoice_id=invoice_id,
                        account_id=account_id,
                        amount=str(amount),
                        currency=currency,
                        status="New",
                        granted=0,
                        created_at=now,
                    )
                )
            row = conn.execute(
                select(invoices).where(invoices.c.invoice_id == invoice_id)
            ).first()
        return _row_to_dict(row)

    def get_invoice(self, invoice_id: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(invoices).where(invoices.c.invoice_id == invoice_id)
            ).first()
        return _row_to_dict(row)

    def mark_invoice_settled(self, invoice_id: str, now: int) -> bool:
        """Atomically mark an invoice settled; return True only on the FIRST call.

        The grant guard: an ``UPDATE ... WHERE granted = 0`` either flips the row
        (rowcount 1 -> this is the first settlement, caller should grant) or
        matches nothing (already granted -> caller must NOT grant again). Makes
        the webhook idempotent against retries and duplicate deliveries.
        """
        with self.engine.begin() as conn:
            result = conn.execute(
                invoices.update()
                .where(invoices.c.invoice_id == invoice_id, invoices.c.granted == 0)
                .values(status="Settled", granted=1, settled_at=now)
            )
            return int(result.rowcount or 0) == 1
