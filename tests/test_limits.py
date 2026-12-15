"""Verification-tier disbursement limits.

The values are provisional assessment defaults; what is being tested here is the
mechanism: an unverified user cannot disburse at all, and a verified user is held
to a per-transaction and a daily ceiling.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.core.errors import LimitExceeded
from app.models.enums import KycTier
from app.models.user import User
from app.services import limits


def _user(session, email: str, tier: KycTier) -> User:
    user = User(
        email=email,
        password_hash="x",
        full_name="Limit Tester",
        kyc_tier=tier,
    )
    session.add(user)
    session.flush()
    return user


def test_defaults_are_seeded_and_configurable(session):
    limits.ensure_default_limits(session)
    rows = {row.tier: row for row in session.scalars(sa.select(limits.LimitsConfig)).all()}
    assert set(rows) == {KycTier.NONE, KycTier.BVN, KycTier.FULL}
    assert rows[KycTier.NONE].daily_disbursement_limit_minor == 0
    assert rows[KycTier.BVN].daily_disbursement_limit_minor == 50_000_00
    assert rows[KycTier.FULL].daily_disbursement_limit_minor == 5_000_000_00

    # Changing a row changes behaviour without a code change.
    rows[KycTier.BVN].daily_disbursement_limit_minor = 1_000_00
    session.flush()
    user = _user(session, "bvn@example.com", KycTier.BVN)
    with pytest.raises(LimitExceeded):
        limits.check_disbursement_allowed(session, user, 2_000_00)


def test_unverified_user_cannot_disburse(session):
    user = _user(session, "none@example.com", KycTier.NONE)
    with pytest.raises(LimitExceeded):
        limits.check_disbursement_allowed(session, user, 100_00)


def test_bvn_user_hits_the_daily_ceiling(session):
    user = _user(session, "capped@example.com", KycTier.BVN)
    limits.check_disbursement_allowed(session, user, 50_000_00)

    from app.models.cycle import Transfer

    session.add(
        Transfer(
            user_id=user.id,
            amount_minor=49_500_00,
            provider_reference="ref-limit-test",
            status="success",
        )
    )
    session.flush()

    check = limits.check_disbursement_allowed(session, user, 500_00)
    assert check.remaining_today_minor == 500_00
    with pytest.raises(LimitExceeded):
        limits.check_disbursement_allowed(session, user, 501_00)


def test_full_tier_has_a_per_transaction_ceiling(session):
    user = _user(session, "full@example.com", KycTier.FULL)
    with pytest.raises(LimitExceeded):
        limits.check_disbursement_allowed(session, user, 2_000_001_00)
    assert limits.check_disbursement_allowed(session, user, 2_000_000_00)
