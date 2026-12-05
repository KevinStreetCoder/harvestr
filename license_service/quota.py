"""Server-authoritative rolling-window quota + 1-hour cap backstop (spec §3, §5).

Free tier (spec §0): **5 recording sessions per rolling 24h window, each capped
at 1 hour**. The count is authoritative on the server because client counters
are trivially reset. The 1h cap is enforced locally by the app *and* here as a
backstop (``heartbeat`` tells a run that has exceeded the cap to stop).

These helpers are pure coordination over :class:`~license_service.store.Store`;
all time is injectable for deterministic tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .store import Store


@dataclass
class StartDecision:
    allowed: bool
    reason: str
    remaining: Optional[int]  # free sessions left after this one; None for paid
    limit: int
    window_reset_at: Optional[int]  # epoch when the window next frees a slot
    max_session_seconds: int


def _window_reset_at(store: Store, account_id: str, window_start: int, window_seconds: int, now: int) -> int:
    """When the oldest in-window session ages out (i.e. a slot frees up)."""
    oldest = store.oldest_session_started_at(account_id, window_start)
    if oldest is None:
        return now + window_seconds
    return oldest + window_seconds


def free_limit_for(account_row, settings) -> int:
    """The effective free session limit (spec §5, §6.2).

    Base is the per-account admin override, else the service-wide default (a
    negative override is treated as 0). Referral bonus sessions are *additive* on
    top, so a redeemed referral and an admin override compose instead of one
    clobbering the other."""
    override = account_row.get("free_limit_override")
    base = settings.free_session_limit if override is None else max(0, int(override))
    bonus = max(0, int(account_row.get("bonus_sessions") or 0))
    return base + bonus


def decide_start(store: Store, account_row, *, now: int, settings) -> StartDecision:
    """Decide whether a session may start; does NOT create the session row."""
    max_sess = settings.max_session_seconds

    # Paid + unexpired => unlimited sessions.
    if account_row["tier"] == "paid" and account_row["paid_expiry"] and now < account_row["paid_expiry"]:
        return StartDecision(
            allowed=True,
            reason="paid",
            remaining=None,
            limit=settings.free_session_limit,
            window_reset_at=None,
            max_session_seconds=max_sess,
        )

    window_seconds = settings.free_window_seconds
    window_start = now - window_seconds
    limit = free_limit_for(account_row, settings)
    used = store.count_sessions_in_window(account_row["account_id"], window_start)

    if used >= limit:
        return StartDecision(
            allowed=False,
            reason="free_quota_exhausted",
            remaining=0,
            limit=limit,
            window_reset_at=_window_reset_at(
                store, account_row["account_id"], window_start, window_seconds, now
            ),
            max_session_seconds=max_sess,
        )

    remaining_after = limit - (used + 1)
    return StartDecision(
        allowed=True,
        reason="free_quota",
        remaining=remaining_after,
        limit=limit,
        # After consuming this slot, the window frees up when the oldest ages
        # out -- compute against the window including the about-to-be-created
        # session (which starts "now", so the oldest is unchanged unless empty).
        window_reset_at=_window_reset_at(
            store, account_row["account_id"], window_start, window_seconds, now
        ),
        max_session_seconds=max_sess,
    )


@dataclass
class QuotaSnapshot:
    """Read-only view of an account's current entitlement + free-tier usage.

    Unlike :func:`decide_start` this never implies a slot will be consumed: it
    reports what the account looks like *right now*, for the status page and the
    admin console. ``remaining`` is how many free sessions are still available.
    """

    tier: str
    paid: bool
    paid_expiry: Optional[int]
    limit: int
    used: int
    remaining: Optional[int]  # None for paid (unlimited)
    window_seconds: int
    window_reset_at: Optional[int]
    max_session_seconds: int
    free_limit_override: Optional[int]


def snapshot(store: Store, account_row, *, now: int, settings) -> QuotaSnapshot:
    """Compute an account's current quota/entitlement view with no side effects."""
    max_sess = settings.max_session_seconds
    is_paid = bool(
        account_row["tier"] == "paid"
        and account_row["paid_expiry"]
        and now < account_row["paid_expiry"]
    )
    override = account_row.get("free_limit_override")
    window_seconds = settings.free_window_seconds
    window_start = now - window_seconds
    used = store.count_sessions_in_window(account_row["account_id"], window_start)
    if is_paid:
        return QuotaSnapshot(
            tier="paid",
            paid=True,
            paid_expiry=account_row["paid_expiry"],
            limit=free_limit_for(account_row, settings),
            used=used,
            remaining=None,
            window_seconds=window_seconds,
            window_reset_at=None,
            max_session_seconds=max_sess,
            free_limit_override=override,
        )
    limit = free_limit_for(account_row, settings)
    remaining = max(0, limit - used)
    return QuotaSnapshot(
        tier="free",
        paid=False,
        paid_expiry=None,
        limit=limit,
        used=used,
        remaining=remaining,
        window_seconds=window_seconds,
        window_reset_at=_window_reset_at(
            store, account_row["account_id"], window_start, window_seconds, now
        ),
        max_session_seconds=max_sess,
        free_limit_override=override,
    )


@dataclass
class HeartbeatDecision:
    ok: bool
    should_stop: bool
    reason: str
    elapsed_seconds: int
    max_session_seconds: int
    seconds_left: int


def decide_heartbeat(session_row, *, client_elapsed: int, now: int, settings) -> HeartbeatDecision:
    """Enforce the 1h cap as a backstop against a session's real wall time.

    Uses the larger of the server-computed elapsed (``now - started_at``) and the
    client-reported elapsed, so a lying or lagging client cannot extend the cap.
    """
    max_sess = settings.max_session_seconds
    server_elapsed = max(0, now - int(session_row["started_at"]))
    elapsed = max(server_elapsed, max(0, int(client_elapsed)))
    if session_row["ended_at"] is not None:
        return HeartbeatDecision(
            ok=False,
            should_stop=True,
            reason="session_already_ended",
            elapsed_seconds=elapsed,
            max_session_seconds=max_sess,
            seconds_left=0,
        )
    if elapsed >= max_sess:
        return HeartbeatDecision(
            ok=True,
            should_stop=True,
            reason="max_session_reached",
            elapsed_seconds=elapsed,
            max_session_seconds=max_sess,
            seconds_left=0,
        )
    return HeartbeatDecision(
        ok=True,
        should_stop=False,
        reason="ok",
        elapsed_seconds=elapsed,
        max_session_seconds=max_sess,
        seconds_left=max_sess - elapsed,
    )
