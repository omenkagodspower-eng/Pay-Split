# Financial correctness review

Scope: the ledger, salary recognition, allocation, rounding, partial failures,
reversals, retries, duplicate prevention and concurrent execution. Every claim here
is backed by a test that fails if the behaviour regresses.

## Invariants

| # | Invariant | Enforced by | Test |
|---|---|---|---|
| I1 | Every transaction's debits equal its credits | `ledger._assert_balanced` refuses to write otherwise | `test_unbalanced_transaction_is_refused` |
| I2 | The whole book sums to zero across all accounts | `ledger.assert_book_balanced` | `test_whole_book_balances_after_a_full_flow` |
| I3 | Balances are derived, never written | `account_balance` reads entries only; wallet cache is a projection | `test_wallet_cached_balance_matches_the_ledger` |
| I4 | A cycle's collection account equals gross minus distributed | `execution_service.reconcile` | `test_reconciliation_endpoint_proves_the_numbers` |
| I5 | Allocations sum to exactly the gross amount | largest-remainder allocation, asserted in the plan | `test_rounding_never_loses_or_invents_a_kobo` |
| I6 | A salary period is distributed at most once | unique `(user_id, period_key)` | `test_second_salary_in_the_same_period_is_not_distributed` |
| I7 | One logical transfer has one provider reference | `uuid5(cycle, rule item)`, unique column | `test_reference_is_deterministic`, `test_creating_the_same_transfer_twice_yields_one_row` |
| I8 | A ledger posting cannot be written twice | unique `idempotency_key` | `test_the_same_idempotency_key_posted_twice_at_once_writes_one_transaction` |
| I9 | A reversal happens at most once | `reversal_transaction_id` guard plus the idempotency key | `test_a_repeated_failure_webhook_reverses_only_once` |
| I10 | An unverified user is never paid out | limits checked before the first posting | `test_unverified_user_salary_is_not_disbursed` |
| I11 | `pending` is never reported as paid | cycle status requires every transfer to settle | `test_pending_is_never_treated_as_paid` |

## The two questions this review was asked to answer

### Can a reversal happen more than once?

No, and there are three independent reasons:

1. `_reverse_commitment` returns immediately if `reversal_transaction_id` is set.
2. The reversal posting uses idempotency key `reversal:<reference>`, unique in the
   database, so a second write returns the first transaction instead of creating one.
3. Webhook events are deduplicated on the provider's event id before any handler runs.

The test that matters sends **three failure callbacks with different event ids**, so
deduplication cannot mask the problem, and asserts exactly one reversal transaction and
one restored balance.

### Is an uncertain provider response reconciled before retrying?

Yes. An uncertain outcome (`timeout`, `5xx`) is recorded as `unknown` and the funds are
committed, because they may have left. On the next pass `dispatch` sees `processing`
and calls `verify_transfer` with the same reference instead of sending again:

* provider says success → settle;
* provider says pending → keep waiting, verify again later;
* provider says the reference does not exist → only then is it safe to re-send, under
  the same reference;
* verification itself fails → wait and verify again, never resend.

`test_an_uncertain_transfer_is_verified_before_any_retry` asserts the initiate call
count does not change while verification is attempted repeatedly.

## Defects found and fixed

### F1. A success arriving after a reversal left the beneficiary unpaid (fixed)

**Was:** a `transfer.success` after a `transfer.failed` set the status to `success`
while `reversal_transaction_id` remained set, so the funds were back in the collection
account and the transfer was considered settled. `dispatch` refuses to act on a
successful transfer, so nothing ever retried: the books said the money had been paid,
the collection account said otherwise, and the beneficiary received nothing.

**Now:** the reversal stays in the ledger as history, and a second transaction
(`recommit:<reference>`) restores the commitment so the books follow the provider. The
conflict is written to the audit log with both transaction ids. Test:
`test_a_success_after_a_reversal_restores_the_commitment`.

### F2. Concurrent duplicates raised an error instead of resolving (fixed)

**Was:** two deliveries of the same salary, or two writers using the same idempotency
key, could both pass the existence check and then hit the unique constraint. The
request failed with a 500, and for a salary the event could end up unprocessed while
the money was recorded.

**Now:** both inserts run inside a savepoint, and the loser re-reads the winner's row
and reports it. Tests: `test_two_salaries_for_one_period_arriving_together_produce_one_cycle`,
`test_the_same_webhook_delivered_twice_at_once_creates_one_cycle`,
`test_the_same_idempotency_key_posted_twice_at_once_writes_one_transaction`.

### F3. A terminal transfer could be re-sent (fixed earlier, regression test added)

`dispatch` now refuses to act on a `success`, `failed` or `reversed` transfer, whatever
calls it, so no code path can resend a written-off payout.

### F4. Cycle status was optimistic (fixed earlier)

A cycle whose payout was still awaiting confirmation reported `completed`. It now
reports `partial` until every transfer settles, and a failure callback downgrades it.

### F5. Paystack amounts were converted to naira (fixed earlier)

Paystack speaks kobo; converting would have underpaid every transfer by 100×. The
regression is pinned by `test_transfer_amount_is_sent_in_kobo`.

## Residual risks

These are known, deliberate and stated rather than hidden:

1. **A permanently ambiguous transfer stays `processing`.** If the provider never gives
   a definitive answer, the transfer keeps being verified on a backoff. It is never
   written off automatically, because writing it off could pay twice. A human must
   reconcile it. This is the safe failure direction, not a resolved state.
2. **A re-commit assumes the funds are still in the collection account.** If they were
   already distributed elsewhere, the collection balance can go negative. That is the
   honest signal that manual reconciliation is needed; the ledger still balances
   overall (I2).
3. **`distributed_minor` is derived from a reference prefix** (`wallet:<cycle>:…`). It
   is correct and tested, but it couples the calculation to the reference format.
4. **No automatic reconciliation job against the provider** for transfers older than a
   day. The manual path exists (`verify_transfer`); an automated sweep is not built.
5. **Mixed fixed and percentage items in one rule** are validated (percentages must
   total 100 when used) but the combination is not exercised by a dedicated test.
