"""referral program columns (account growth)

Revision ID: 0004_referral_program
Revises: 0003_device_activations
Create Date: 2026-12-05

Adds the referral columns to ``accounts`` (spec §6.2). Account-growth only: a
random per-account ``referral_code``, the ``referred_by`` code an account
redeemed (set once), additive ``bonus_sessions`` and a ``referral_count``.
Everything is an opaque code or an integer, so it stays zero-PII, and it shares
no recordings or content of any kind.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_referral_program"
down_revision = "0003_device_activations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("referral_code", sa.String(length=24), nullable=True))
    op.add_column("accounts", sa.Column("referred_by", sa.String(length=24), nullable=True))
    op.add_column(
        "accounts",
        sa.Column("bonus_sessions", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "accounts",
        sa.Column("referral_count", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.create_index(
        "idx_accounts_referral_code", "accounts", ["referral_code"], unique=True
    )


def downgrade() -> None:
    op.drop_index("idx_accounts_referral_code", table_name="accounts")
    op.drop_column("accounts", "referral_count")
    op.drop_column("accounts", "bonus_sessions")
    op.drop_column("accounts", "referred_by")
    op.drop_column("accounts", "referral_code")
