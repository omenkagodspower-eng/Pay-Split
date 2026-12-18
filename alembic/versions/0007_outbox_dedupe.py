"""outbox dedupe key

Revision ID: 0007_outbox_dedupe
Revises: 0006_webhook_claim_and_identity
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_outbox_dedupe"
down_revision = "0006_webhook_claim"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outbox_messages", sa.Column("dedupe_key", sa.String(200), nullable=True))
    op.create_index(
        "ux_outbox_messages_dedupe",
        "outbox_messages",
        ["dedupe_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_outbox_messages_dedupe", table_name="outbox_messages")
    op.drop_column("outbox_messages", "dedupe_key")
