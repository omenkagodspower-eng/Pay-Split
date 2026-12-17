"""dispatch claim lease

A durable claim on the next provider call, so two workers that both see a due
transfer cannot both send it. The row lock serialises them, but it is released
before the network call by design; the claim is what covers that window.

The downgrade refuses while any transfer still carries a claim token, expired or
not: see its docstring for the safe rollback procedure a person must follow.

Revision ID: 0005_dispatch_claim
Revises: 0004_reconciliation
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0005_dispatch_claim"
down_revision = "0004_reconciliation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transfers", sa.Column("dispatch_claimed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("transfers", sa.Column("dispatch_claimed_by", sa.String(64), nullable=True))
    op.add_column("transfers", sa.Column("dispatch_claim_token", sa.String(64), nullable=True))
    op.create_index(
        "ix_transfers_dispatch_claim", "transfers", ["status", "dispatch_claimed_at"]
    )


def downgrade() -> None:
    # Dropping the claim while a worker is mid-dispatch removes the only durable record
    # that a provider call is in flight: the old code would have no claim to respect,
    # and two workers could send the same payout reference. Refuse while any row still
    # carries a token, and require a human to clear it deliberately.
    #
    # Waiting for the lease to expire is NOT enough, and the guard counts expired claims
    # too. The lease decides when a claim may be *taken over*; it never clears the
    # token, so an abandoned claim stays visible here forever. That is the point: a
    # token is evidence that someone started a provider call and never recorded its
    # answer.
    #
    # A finished HTTP request proves nothing about the payout. A request can return an
    # error after the provider has already accepted the instruction, and a request can
    # time out while the transfer goes on to settle. Neither a response nor a timeout is
    # evidence that the money stopped moving. The only evidence that a payout is
    # finished is the provider's own record for that reference, together with our own
    # record of the outcome. That is why a person clears the claims after checking, and
    # why nothing clears them on a timer.
    #
    # Safe rollback procedure, in this order. Every step is required, not advisory:
    #
    #   1. stop every scheduler worker and API instance, so no dispatch can start during
    #      the migration (the check below is a point-in-time guard, not a lock);
    #   2. for every transfer that still carries a claim token, check the provider's
    #      record for that reference: a completed transfer, a failed transfer, or no
    #      record at all;
    #   3. confirm that each of those payouts has a final, known outcome which is already
    #      recorded in this database (the transfer settled, or its failure reversed and
    #      audited), or that it has been reconciled through the normal reconciliation
    #      path. An outcome that exists only in the provider's dashboard is not enough:
    #      it has to be in our ledger, or reconciled into it;
    #   4. do NOT clear a claim whose payout the provider still reports as pending or
    #      processing, or whose outcome cannot be established. Those transfers must be
    #      reconciled first, and this rollback waits until they are. Clearing the claim
    #      would not lose the payout, but it would lose the record that the payout was
    #      never accounted for;
    #   5. only after all of the above, clear the stale claims explicitly, as their own
    #      statement:
    #
    #        UPDATE transfers
    #           SET dispatch_claimed_at = NULL,
    #               dispatch_claimed_by = NULL,
    #               dispatch_claim_token = NULL
    #         WHERE dispatch_claim_token IS NOT NULL;
    #
    #      confirm the affected row count is the number established in steps 2-3, then
    #      run the downgrade again. This statement is the only thing that clears a token;
    #      nothing in the application does it on a schedule, because doing so
    #      automatically would erase the evidence that a call was never accounted for.
    #
    # The reconciliation guard from 0004 must also already be satisfied, since the
    # downgrade continues past this revision into that one.
    #
    # Lease bookkeeping only: no financial evidence lives in these columns, and a claim
    # is meaningless without the code that honours it.
    connection = op.get_bind()
    claimed = connection.execute(
        sa.text("SELECT count(*) FROM transfers WHERE dispatch_claim_token IS NOT NULL")
    ).scalar_one()
    if claimed:
        raise RuntimeError(
            f"refusing to downgrade: {claimed} transfer(s) still hold a dispatch claim, "
            "expired or not. A claim means a provider call may have been in flight, and "
            "the older code has no claim to respect, so rolling back now could let a "
            "second worker send the same payout reference. Stop every scheduler worker "
            "and API instance, check the provider's record for each claimed reference, "
            "and confirm every payout has a final outcome already recorded here or "
            "reconciled. A finished or timed-out HTTP request does not prove the payout "
            "finished. Do not clear a claim whose payout the provider still reports as "
            "pending or processing, or whose outcome is unknown: reconcile it first. "
            "Only then clear the stale claims (UPDATE transfers SET dispatch_claimed_at "
            "= NULL, dispatch_claimed_by = NULL, dispatch_claim_token = NULL WHERE "
            "dispatch_claim_token IS NOT NULL), check the affected row count, and run the "
            "downgrade again. Waiting for the lease to expire will not clear this: expiry "
            "only permits a takeover, it leaves the token in place."
        )

    op.drop_index("ix_transfers_dispatch_claim", table_name="transfers")
    op.drop_column("transfers", "dispatch_claim_token")
    op.drop_column("transfers", "dispatch_claimed_by")
    op.drop_column("transfers", "dispatch_claimed_at")
