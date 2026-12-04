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

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from .db import accounts, sessions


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
