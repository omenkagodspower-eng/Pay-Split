"""kyc check type, pay-cycle execution bookkeeping, transfer reversal link

Revision ID: 0002_execution
Revises: 0001_initial
Create Date: 2026-12-15 12:34:20.944525

Additive only: no existing column changes shape and no data is rewritten.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_execution"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK_TYPE = sa.Enum(
    "bvn", "nin", "liveness", name="kyc_check_type", native_enum=False, length=16
)


def upgrade() -> None:
    # Existing rows (if any) predate liveness, so they are BVN attempts by default.
    op.add_column(
        "kyc_verifications",
        sa.Column("check_type", CHECK_TYPE, nullable=False, server_default="bvn"),
    )
    op.alter_column("kyc_verifications", "check_type", server_default=None)

    # A worker that dies mid-execution must be recognisable as stale.
    op.add_column(
        "pay_cycles", sa.Column("execution_started_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "pay_cycles",
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
    )

    # A confirmed failure reverses the commitment; both postings stay in the ledger.
    op.add_column("transfers", sa.Column("reversal_transaction_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_transfers_reversal_transaction_id_ledger_transactions"),
        "transfers",
        "ledger_transactions",
        ["reversal_transaction_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_transfers_reversal_transaction_id_ledger_transactions"),
        "transfers",
        type_="foreignkey",
    )
    op.drop_column("transfers", "reversal_transaction_id")
    op.drop_column("pay_cycles", "attempts")
    op.drop_column("pay_cycles", "execution_started_at")
    op.drop_column("kyc_verifications", "check_type")
