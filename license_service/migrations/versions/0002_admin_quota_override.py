"""admin free-quota override column

Revision ID: 0002_admin_quota_override
Revises: 0001_initial
Create Date: 2026-12-04

Adds ``accounts.free_limit_override`` so the admin console can raise or clamp a
single account's free session limit without touching the service-wide default
(spec §5). NULL keeps the global default. Still zero-PII (an integer).
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_admin_quota_override"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("free_limit_override", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("accounts", "free_limit_override")
