"""Split rule CRUD and validation.

A rule is the user's instruction about where salary should go. It is validated
on write, snapshotted at execution time, and never evaluated against a live rule
while a cycle is running.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.errors import Conflict, NotFound, ValidationError
from app.models.beneficiary import Beneficiary
from app.models.enums import SplitRuleMode, SplitTargetType, WalletKind
from app.models.ledger import Wallet
from app.models.split_rule import SplitRule, SplitRuleItem
from app.models.user import User
from app.services import split_engine
from app.services.split_engine import SplitItem


@dataclass(frozen=True)
class ItemInput:
    target_type: SplitTargetType
    target_id: uuid.UUID
    fixed_amount_minor: int | None = None
    percentage_bp: int | None = None
    label: str | None = None


def _check_targets(session: Session, user: User, items: list[ItemInput]) -> None:
    for item in items:
        if item.target_type is SplitTargetType.BENEFICIARY:
            owned = session.scalar(
                sa.select(Beneficiary.id).where(
                    Beneficiary.id == item.target_id,
                    Beneficiary.user_id == user.id,
                    Beneficiary.is_active.is_(True),
                )
            )
            if owned is None:
                raise ValidationError(
                    "beneficiary is not available to this user",
                    target_id=str(item.target_id),
                )
        elif item.target_type is SplitTargetType.WALLET:
            owned = session.scalar(
                sa.select(Wallet.id).where(
                    Wallet.id == item.target_id, Wallet.user_id == user.id
                )
            )
            if owned is None:
                raise ValidationError(
                    "wallet is not available to this user", target_id=str(item.target_id)
                )


def _engine_items(items: list[ItemInput]) -> list[SplitItem]:
    return [
        SplitItem(
            key=str(index),
            target_type=item.target_type,
            target_id=item.target_id,
            label=item.label,
            fixed_amount_minor=item.fixed_amount_minor,
            percentage_bp=item.percentage_bp,
        )
        for index, item in enumerate(items)
    ]


def _validate(mode: SplitRuleMode, items: list[ItemInput]) -> None:
    split_engine.validate_items(mode, _engine_items(items))


def _write_items(session: Session, rule: SplitRule, items: list[ItemInput]) -> None:
    # Delete and flush before inserting: (rule_id, position) is unique, so the old
    # rows must be gone before the replacements claim the same positions.
    if rule.items:
        for existing in list(rule.items):
            session.delete(existing)
        rule.items.clear()
        session.flush()
    for position, item in enumerate(items):
        rule.items.append(
            SplitRuleItem(
                position=position,
                target_type=item.target_type,
                beneficiary_id=(
                    item.target_id
                    if item.target_type is SplitTargetType.BENEFICIARY
                    else None
                ),
                wallet_id=(
                    item.target_id if item.target_type is SplitTargetType.WALLET else None
                ),
                fixed_amount_minor=item.fixed_amount_minor,
                percentage_bp=item.percentage_bp,
            )
        )


def create_rule(
    session: Session,
    user: User,
    *,
    name: str,
    mode: SplitRuleMode,
    items: list[ItemInput],
    priority: int = 0,
    activate: bool = False,
) -> SplitRule:
    if len(name.strip()) < 2:
        raise ValidationError("rule name is too short")
    duplicate = session.scalar(
        sa.select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.name == name.strip())
    )
    if duplicate is not None:
        raise Conflict("a rule with this name already exists")

    _validate(mode, items)
    _check_targets(session, user, items)

    if activate:
        _assert_can_activate(session, user, exclude_rule_id=None)

    rule = SplitRule(
        user_id=user.id, name=name.strip(), mode=mode, priority=priority, is_active=activate
    )
    session.add(rule)
    session.flush()
    _write_items(session, rule, items)
    session.flush()
    return rule


def _assert_can_activate(
    session: Session, user: User, *, exclude_rule_id: uuid.UUID | None
) -> None:
    stmt = sa.select(sa.func.count()).select_from(SplitRule).where(
        SplitRule.user_id == user.id, SplitRule.is_active.is_(True)
    )
    if exclude_rule_id is not None:
        stmt = stmt.where(SplitRule.id != exclude_rule_id)
    if session.scalar(stmt):
        raise Conflict(
            "another split rule is already active; deactivate it before activating this one"
        )


def list_rules(session: Session, user: User) -> list[SplitRule]:
    return list(
        session.scalars(
            sa.select(SplitRule)
            .where(SplitRule.user_id == user.id)
            .order_by(SplitRule.priority, SplitRule.created_at)
        ).all()
    )


def get_rule(session: Session, user: User, rule_id: uuid.UUID) -> SplitRule:
    rule = session.scalar(
        sa.select(SplitRule).where(SplitRule.id == rule_id, SplitRule.user_id == user.id)
    )
    if rule is None:
        raise NotFound("split rule not found")
    return rule


def get_active_rule(session: Session, user: User) -> SplitRule | None:
    return session.scalar(
        sa.select(SplitRule).where(
            SplitRule.user_id == user.id, SplitRule.is_active.is_(True)
        )
    )


def update_rule(
    session: Session,
    user: User,
    rule_id: uuid.UUID,
    *,
    name: str | None = None,
    priority: int | None = None,
    mode: SplitRuleMode | None = None,
    items: list[ItemInput] | None = None,
) -> SplitRule:
    rule = get_rule(session, user, rule_id)
    new_mode = mode or rule.mode

    if items is not None:
        _validate(new_mode, items)
        _check_targets(session, user, items)

    if name is not None and name.strip() != rule.name:
        clash = session.scalar(
            sa.select(SplitRule).where(
                SplitRule.user_id == user.id,
                SplitRule.name == name.strip(),
                SplitRule.id != rule.id,
            )
        )
        if clash is not None:
            raise Conflict("a rule with this name already exists")
        rule.name = name.strip()

    if priority is not None:
        if priority < 0:
            raise ValidationError("priority cannot be negative")
        rule.priority = priority

    rule.mode = new_mode
    if items is not None:
        _write_items(session, rule, items)
    rule.version = rule.version + 1
    session.flush()
    return rule


def activate_rule(session: Session, user: User, rule_id: uuid.UUID) -> SplitRule:
    rule = get_rule(session, user, rule_id)
    _assert_can_activate(session, user, exclude_rule_id=rule.id)
    if not rule.items:
        raise ValidationError("a rule needs at least one destination before activation")
    rule.is_active = True
    session.flush()
    return rule


def deactivate_rule(session: Session, user: User, rule_id: uuid.UUID) -> SplitRule:
    rule = get_rule(session, user, rule_id)
    rule.is_active = False
    session.flush()
    return rule


def delete_rule(session: Session, user: User, rule_id: uuid.UUID) -> None:
    rule = get_rule(session, user, rule_id)
    if rule.is_active:
        raise Conflict("deactivate the rule before deleting it")
    session.delete(rule)
    session.flush()


def to_split_items(rule: SplitRule) -> list[SplitItem]:
    """Convert a persisted rule into engine input."""
    items: list[SplitItem] = []
    for item in sorted(rule.items, key=lambda row: row.position):
        target_id = (
            item.beneficiary_id
            if item.target_type is SplitTargetType.BENEFICIARY
            else item.wallet_id
        )
        if target_id is None:  # pragma: no cover - DB constraint prevents this
            raise ValidationError("rule item has no target")
        items.append(
            SplitItem(
                key=str(item.id),
                target_type=item.target_type,
                target_id=target_id,
                label=str(item.position),
                fixed_amount_minor=item.fixed_amount_minor,
                percentage_bp=item.percentage_bp,
            )
        )
    return items


def savings_wallet(session: Session, user: User) -> Wallet | None:
    return session.scalar(
        sa.select(Wallet).where(Wallet.user_id == user.id, Wallet.kind == WalletKind.SAVINGS)
    )
