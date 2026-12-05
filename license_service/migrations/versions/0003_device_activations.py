"""device activations (multi-device paid accounts)

Revision ID: 0003_device_activations
Revises: 0002_admin_quota_override
Create Date: 2026-12-05

Adds the ``activations`` table so a paid account can be bound to up to N
machines (spec §6.2, ``TROVE_MAX_ACTIVATIONS``, default 2). Zero-PII: each row
holds an opaque server-issued activation id, the opaque account it belongs to,
and the client's salted machine-fingerprint hash. One row per
(account_id, machine_fingerprint) via a unique index, so re-activating the same
device reuses its slot instead of consuming a new one.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_device_activations"
down_revision = "0002_admin_quota_override"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "activations",
        sa.Column("activation_id", sa.String(length=64), primary_key=True),
        sa.Column("account_id", sa.String(length=32), nullable=False),
        sa.Column("machine_fingerprint", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("last_seen", sa.BigInteger(), nullable=False),
    )
    op.create_index("idx_activations_account", "activations", ["account_id"])
    op.create_index(
        "idx_activations_acct_fp",
        "activations",
        ["account_id", "machine_fingerprint"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("idx_activations_acct_fp", table_name="activations")
    op.drop_index("idx_activations_account", table_name="activations")
    op.drop_table("activations")
