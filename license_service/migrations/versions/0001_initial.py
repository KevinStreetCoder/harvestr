"""initial metering schema (accounts + sessions)

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-04

Zero-PII schema (spec §5, §9.1): opaque account_id, random public_key, tier /
entitlement fields, salted machine_fingerprint, and session timestamps only.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("account_id", sa.String(length=32), primary_key=True),
        sa.Column("public_key", sa.Text(), nullable=False),
        sa.Column("tier", sa.String(length=16), nullable=False, server_default="free"),
        sa.Column("paid_expiry", sa.BigInteger(), nullable=True),
        sa.Column("activation_id", sa.Text(), nullable=True),
        sa.Column("machine_fingerprint", sa.Text(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("last_seen", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "sessions",
        sa.Column("session_id", sa.String(length=64), primary_key=True),
        sa.Column("account_id", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.BigInteger(), nullable=False),
        sa.Column("last_heartbeat", sa.BigInteger(), nullable=False),
        sa.Column("ended_at", sa.BigInteger(), nullable=True),
        sa.Column("stop_reason", sa.Text(), nullable=True),
    )
    op.create_index(
        "idx_sessions_acct_started", "sessions", ["account_id", "started_at"]
    )


def downgrade() -> None:
    op.drop_index("idx_sessions_acct_started", table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("accounts")
