"""transfer status for reconciliation, and the record of why

Revision ID: 0004_reconciliation
Revises: 0003_rate_limits
Create Date: 2026-12-15 13:52:00.000000

Additive only. The status column widens to hold the new value; no row is
rewritten and no existing value changes meaning.

`transfer_status` is a VARCHAR with no check constraint (SQLAlchemy builds the
enum as a string column), so the new member needs no type change beyond the
width: `reconciliation_required` is 23 characters and the column held 16.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_reconciliation"
down_revision: str | None = "0003_rate_limits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "transfers",
        "status",
        existing_type=sa.String(length=16),
        type_=sa.String(length=32),
        existing_nullable=False,
    )
    op.add_column(
        "transfers",
        sa.Column("reconciliation_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "transfers",
        sa.Column("reconciliation_detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("transfers", "reconciliation_detail")
    op.drop_column("transfers", "reconciliation_attempts")
    # Any row parked for reconciliation is written off before the column narrows,
    # because the narrower column cannot hold the value and silently truncating a
    # financial status would be worse than refusing to book it.
    op.execute(
        "UPDATE transfers SET status = 'failed' WHERE status = 'reconciliation_required'"
    )
    op.alter_column(
        "transfers",
        "status",
        existing_type=sa.String(length=32),
        type_=sa.String(length=16),
        existing_nullable=False,
    )
