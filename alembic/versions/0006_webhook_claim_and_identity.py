"""webhook claim columns and the database identity marker

Two nullable columns that will let a later release fence webhook ownership with a
dedicated token, and the single-row marker that proves the migration connection and
the application connection reach the same database.

Nothing reads the claim columns yet: they are added now so the fencing release can be
a code-only change. Existing events are deliberately left unclaimed (both columns
NULL), which the future takeover predicate reads as "available".

Revision ID: 0006_webhook_claim
Revises: 0005_dispatch_claim
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0006_webhook_claim"
down_revision = "0005_dispatch_claim"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("webhook_events", sa.Column("claim_token", sa.Uuid(), nullable=True))
    op.add_column(
        "webhook_events", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True)
    )
    # Both set or both null: a token without a timestamp (or the reverse) cannot be
    # interpreted, and the takeover predicate would have to guess.
    op.create_check_constraint(
        "ck_webhook_events_claim_pair",
        "webhook_events",
        "(claim_token IS NULL) = (claimed_at IS NULL)",
    )

    op.create_table(
        "migration_identity",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("token", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id = 1", name="ck_migration_identity_single_row"),
    )
    # Exactly one row, written once. ON CONFLICT DO NOTHING means a re-run, or two
    # instances racing under the migration lock, cannot replace an existing token.
    op.execute(
        "INSERT INTO migration_identity (id, token) "
        "VALUES (1, gen_random_uuid()) ON CONFLICT (id) DO NOTHING"
    )


def downgrade() -> None:
    op.drop_table("migration_identity")
    op.drop_constraint("ck_webhook_events_claim_pair", "webhook_events", type_="check")
    op.drop_column("webhook_events", "claimed_at")
    op.drop_column("webhook_events", "claim_token")
