"""transfer status for reconciliation, and the record of why

Revision ID: 0004_reconciliation
Revises: 0003_rate_limits
Create Date: 2026-12-15 13:52:00.000000

Additive only. The status column widens to hold the new value; no row is
rewritten and no existing value changes meaning.

`transfer_status` is a VARCHAR with no check constraint (SQLAlchemy builds the
enum as a string column), so the new member needs no type change beyond the
width: `reconciliation_required` is 23 characters and the column held 16.

The downgrade refuses to run while any transfer is parked for reconciliation.
Rolling back would have to either truncate a financial status or drop the
evidence of a payout nobody has accounted for, and both destroy history that a
person still has to resolve. Refusing is the only option that keeps the record
honest, so an operator resolves or explicitly abandons the open cases first.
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
        sa.Column("reconciliation_detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    # Never destroy reconciliation evidence. A parked transfer is money whose
    # position nobody has established yet; dropping the columns would delete the
    # only record of it and narrowing the status would have to invent an answer.
    connection = op.get_bind()
    parked = connection.execute(
        sa.text(
            "SELECT count(*) FROM transfers WHERE status = 'reconciliation_required'"
        )
    ).scalar_one()
    if parked:
        raise RuntimeError(
            f"refusing to downgrade: {parked} transfer(s) are still parked for "
            "reconciliation. Resolve them through the reconciliation endpoint "
            "(POST /api/v1/internal/reconciliations/{id}) before rolling back, "
            "because the downgrade would delete the evidence of an unaccounted payout."
        )

    op.drop_column("transfers", "reconciliation_detail")
    op.alter_column(
        "transfers",
        "status",
        existing_type=sa.String(length=32),
        type_=sa.String(length=16),
        existing_nullable=False,
    )
