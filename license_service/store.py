"""Zero-PII metering store (SQLite).

Stores only what spec §5 permits: ``account_id -> {tier, entitlements, rolling
usage, last_seen}``. There are **no** model names, URLs, recordings, or client
IPs here. The ``public_key`` column is a random Ed25519 point (needed to verify
signed requests) and the ``machine_fingerprint`` is a salted hash -- neither
identifies a person.

Usage is metered as rows in ``sessions`` (just timestamps + an opaque id), so a
rolling-window count is a single ``COUNT(*) WHERE started_at >= now - window``.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id          TEXT PRIMARY KEY,
    public_key          TEXT NOT NULL,
    tier                TEXT NOT NULL DEFAULT 'free',
    paid_expiry         INTEGER,            -- epoch secs; NULL for free
    activation_id       TEXT,
    machine_fingerprint TEXT,               -- salted hash, non-identifying
    created_at          INTEGER NOT NULL,
    last_seen           INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,        -- opaque, server-issued
    account_id     TEXT NOT NULL,
    started_at     INTEGER NOT NULL,
    last_heartbeat INTEGER NOT NULL,
    ended_at       INTEGER,                 -- NULL == still open
    stop_reason    TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_acct_started
    ON sessions (account_id, started_at);
"""


class Store:
    """Thread-safe thin wrapper over a single SQLite connection."""

    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- accounts ----------------------------------------------------------

    def upsert_account_seen(self, account_id: str, public_key_b64: str, now: int) -> sqlite3.Row:
        """Register the account if new, bump ``last_seen``, return the row."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO accounts (account_id, public_key, tier, created_at, last_seen)
                VALUES (?, ?, 'free', ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET last_seen = excluded.last_seen
                """,
                (account_id, public_key_b64, now, now),
            )
            self._conn.commit()
            return self._conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()

    def get_account(self, account_id: str) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()

    def set_paid(
        self,
        account_id: str,
        *,
        paid_expiry: int,
        activation_id: str,
        machine_fingerprint: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE accounts
                   SET tier = 'paid',
                       paid_expiry = ?,
                       activation_id = ?,
                       machine_fingerprint = ?
                 WHERE account_id = ?
                """,
                (paid_expiry, activation_id, machine_fingerprint, account_id),
            )
            self._conn.commit()

    # --- sessions / rolling window ----------------------------------------

    def count_sessions_in_window(self, account_id: str, window_start: int) -> int:
        """Rolling-window session count (the metered free-tier counter)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM sessions "
                "WHERE account_id = ? AND started_at >= ?",
                (account_id, window_start),
            ).fetchone()
            return int(row["n"])

    def oldest_session_started_at(self, account_id: str, window_start: int) -> Optional[int]:
        """``started_at`` of the oldest session still inside the window, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(started_at) AS t FROM sessions "
                "WHERE account_id = ? AND started_at >= ?",
                (account_id, window_start),
            ).fetchone()
            return None if row["t"] is None else int(row["t"])

    def create_session(self, session_id: str, account_id: str, now: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (session_id, account_id, started_at, last_heartbeat) "
                "VALUES (?, ?, ?, ?)",
                (session_id, account_id, now, now),
            )
            self._conn.commit()

    def get_session(self, session_id: str) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()

    def touch_session(self, session_id: str, now: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET last_heartbeat = ? WHERE session_id = ?",
                (now, session_id),
            )
            self._conn.commit()

    def end_session(self, session_id: str, now: int, reason: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET ended_at = ?, stop_reason = ? "
                "WHERE session_id = ? AND ended_at IS NULL",
                (now, reason, session_id),
            )
            self._conn.commit()
