"""Database schema + engine (PostgreSQL via SQLAlchemy Core).

The metering store is PostgreSQL in every environment (dev, test, prod) so there
is a single code path and the Alembic migrations are authoritative. SQLAlchemy
Core (not the ORM) keeps the queries explicit and the rows plain.

Zero-PII (spec §5, §9.1): the columns hold an opaque ``account_id``, the random
Ed25519 ``public_key``, the tier/entitlement fields, a salted
``machine_fingerprint`` hash, and session *timestamps*. Nothing identifies a
person.

The same ``MetaData`` object is imported by Alembic's ``env.py`` so migrations
and the app never drift.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    Index,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
)
from sqlalchemy.engine import Engine

metadata = MetaData()

accounts = Table(
    "accounts",
    metadata,
    Column("account_id", String(32), primary_key=True),
    Column("public_key", Text, nullable=False),
    Column("tier", String(16), nullable=False, server_default="free"),
    Column("paid_expiry", BigInteger, nullable=True),  # epoch secs; NULL for free
    Column("activation_id", Text, nullable=True),
    Column("machine_fingerprint", Text, nullable=True),  # salted hash
    # Admin override of the free session limit for this one account (spec §5 is
    # the global default; this lets support grant/clamp a single account). NULL
    # == use the service-wide default. Still zero-PII: it's an integer.
    Column("free_limit_override", BigInteger, nullable=True),
    # Referral program (account growth only, spec §6.2). All opaque integers /
    # random codes -- zero-PII, and NOTHING to do with recordings or content.
    #   referral_code   -- this account's own shareable code (random, unique)
    #   referred_by     -- the code this account redeemed (set once, ever)
    #   bonus_sessions  -- extra free sessions granted by referrals (additive on
    #                      top of the base/override free limit)
    #   referral_count  -- how many new accounts have redeemed this account's code
    Column("referral_code", String(24), nullable=True),
    Column("referred_by", String(24), nullable=True),
    Column("bonus_sessions", BigInteger, nullable=False, server_default="0"),
    Column("referral_count", BigInteger, nullable=False, server_default="0"),
    Column("created_at", BigInteger, nullable=False),
    Column("last_seen", BigInteger, nullable=False),
    Index("idx_accounts_referral_code", "referral_code", unique=True),
)

sessions = Table(
    "sessions",
    metadata,
    Column("session_id", String(64), primary_key=True),  # opaque, server-issued
    Column("account_id", String(32), nullable=False),
    Column("started_at", BigInteger, nullable=False),
    Column("last_heartbeat", BigInteger, nullable=False),
    Column("ended_at", BigInteger, nullable=True),  # NULL == still open
    Column("stop_reason", Text, nullable=True),
    Index("idx_sessions_acct_started", "account_id", "started_at"),
)

# Device activations for a paid account (multi-device support, spec §6.2). A
# paid account may be activated on up to N machines (``max_activations``, default
# 2). Zero-PII: each row holds an opaque server-issued ``activation_id``, the
# opaque account it belongs to, and the client's salted ``machine_fingerprint``
# hash -- nothing that identifies a person or a machine. One row per
# (account_id, machine_fingerprint); re-activating the same device reuses its
# slot instead of consuming a new one.
activations = Table(
    "activations",
    metadata,
    Column("activation_id", String(64), primary_key=True),  # opaque, server-issued
    Column("account_id", String(32), nullable=False),
    Column("machine_fingerprint", Text, nullable=False),  # salted hash, opaque
    Column("created_at", BigInteger, nullable=False),
    Column("last_seen", BigInteger, nullable=False),
    Index("idx_activations_account", "account_id"),
    Index("idx_activations_acct_fp", "account_id", "machine_fingerprint", unique=True),
)

# Crypto (BTCPay) invoices. Zero-PII: a provider invoice id, the opaque account
# it is tied to, the plan amount/currency, and status/timestamps. The ``granted``
# flag makes the "InvoiceSettled -> grant paid" webhook idempotent: the same
# invoice can never double-grant, however many times the webhook is delivered.
invoices = Table(
    "invoices",
    metadata,
    Column("invoice_id", String(128), primary_key=True),  # provider (or mock) id
    Column("account_id", String(32), nullable=False),
    Column("amount", String(32), nullable=False),
    Column("currency", String(8), nullable=False),
    Column("status", String(24), nullable=False, server_default="New"),
    Column("granted", BigInteger, nullable=False, server_default="0"),  # 0/1
    Column("created_at", BigInteger, nullable=False),
    Column("settled_at", BigInteger, nullable=True),
    Index("idx_invoices_account", "account_id"),
)


def make_engine(
    url: str,
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
    pool_recycle: int = 1800,
    echo: bool = False,
) -> Engine:
    """Create a pooled SQLAlchemy engine.

    ``pool_pre_ping`` makes the pool resilient to Postgres dropping idle
    connections (common behind pgbouncer / container restarts).
    """
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=pool_recycle,
        pool_pre_ping=True,
        future=True,
        echo=echo,
    )


def create_all(engine: Engine) -> None:
    """Create tables directly (used by tests; prod uses Alembic migrations)."""
    metadata.create_all(engine)
