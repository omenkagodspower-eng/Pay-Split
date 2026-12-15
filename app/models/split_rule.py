from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import SplitRuleMode, SplitTargetType, enum_column


class SplitRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "split_rules"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    mode: Mapped[SplitRuleMode] = mapped_column(
        enum_column(SplitRuleMode, "split_rule_mode", 16),
        nullable=False,
    )
    priority: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    effective_from: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)

    items: Mapped[list[SplitRuleItem]] = relationship(
        back_populates="rule", cascade="all, delete-orphan", order_by="SplitRuleItem.position"
    )

    __table_args__ = (
        sa.UniqueConstraint("user_id", "name", name="user_rule_name"),
        sa.CheckConstraint("priority >= 0", name="priority_non_negative"),
    )


class SplitRuleItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One destination of a rule.

    ``percentage_bp`` is basis points (1% = 100bp) so a percentage is always an
    exact integer. ``fixed_amount_minor`` is kobo.
    """

    __tablename__ = "split_rule_items"

    rule_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("split_rules.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    target_type: Mapped[SplitTargetType] = mapped_column(
        enum_column(SplitTargetType, "split_target_type", 16),
        nullable=False,
    )
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("beneficiaries.id", ondelete="RESTRICT")
    )
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("wallets.id", ondelete="RESTRICT")
    )
    fixed_amount_minor: Mapped[int | None] = mapped_column(sa.BigInteger)
    percentage_bp: Mapped[int | None] = mapped_column(sa.Integer)

    rule: Mapped[SplitRule] = relationship(back_populates="items")

    __table_args__ = (
        sa.CheckConstraint(
            "(target_type = 'beneficiary' AND beneficiary_id IS NOT NULL AND wallet_id IS NULL)"
            " OR (target_type = 'wallet' AND wallet_id IS NOT NULL AND beneficiary_id IS NULL)",
            name="target_reference_matches_type",
        ),
        sa.CheckConstraint(
            "(fixed_amount_minor IS NOT NULL AND percentage_bp IS NULL)"
            " OR (fixed_amount_minor IS NULL AND percentage_bp IS NOT NULL)",
            name="exactly_one_amount_form",
        ),
        sa.CheckConstraint(
            "fixed_amount_minor IS NULL OR fixed_amount_minor > 0", name="fixed_amount_positive"
        ),
        sa.CheckConstraint(
            "percentage_bp IS NULL OR (percentage_bp > 0 AND percentage_bp <= 10000)",
            name="percentage_within_bounds",
        ),
        sa.UniqueConstraint("rule_id", "position", name="rule_position"),
    )
