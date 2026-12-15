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

**I13. A reconciliation decision is one serialised unit of work.** The balance check
and the posting hold a row lock on the transfer and then on its collection account, so two
decisions cannot both read the same balance and both spend it. No application-level check
is relied on: the database enforces it, and a test with two real transactions proves the
second decision blocks, re-reads the new balance and is refused. Tests:
`test_two_decisions_on_one_account_cannot_both_spend_the_same_balance`,
`test_a_second_decision_waits_for_the_first_and_then_sees_the_new_balance`,
`test_three_decisions_at_once_never_overdraw_the_account`.

**I12. A late success is never booked automatically.** A payout the provider says succeeded
after the funds were returned is parked as `reconciliation_required` with the evidence
attached. Only an explicit, audited reconciliation decision can book it, and only when the
transfer's own collection account can cover the amount. No automatic process may move money
out of that state. Tests: `tests/test_late_success_reconciliation.py`.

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

**Nothing is booked automatically (corrected after review).** The first version of this
fix restored the commitment whenever the ledger covered it *and* Paystack's balance
endpoint reported enough cash. Review rejected that: Paystack reports a **merchant-wide**
balance, not a balance per dedicated account, so a healthy merchant balance may be another
customer's money. It cannot prove that *this customer's* collection account still holds the
amount, and using it would have been guessing with someone else's funds.

Paystack exposes no per-dedicated-account balance, so the position cannot be established
from provider data at all. The honest consequence is that nothing is booked automatically:

* a late success always moves the transfer to `reconciliation_required`;
* nothing is posted, no provider instruction is sent, and the funds stay counted as held,
  so the collection balance remains honest;
* `available_balance()` was removed from the provider protocol rather than left available
  for a future decision it cannot support.

The transfer records the evidence an operator needs: the reason, the amount, its own
collection account's ledger balance at detection, the provider reference and transfer code,
the commitment and reversal transaction ids, the conflicting event and the time.

**The explicit reconciliation step.** Resolution is a decision, not a retry loop. A person
calls the internal endpoint:

```
GET  /api/v1/internal/reconciliations                  # open cases with their evidence
POST /api/v1/internal/reconciliations/{transfer_id}
     {"decision": "restore_commitment" | "leave_unresolved",
      "operator": "...", "note": "..."}
```

`restore_commitment` posts the recommit that makes the books agree with the provider. It is
refused (409) when the transfer's own collection account cannot cover the amount, because a
debit the funds cannot support is the overdraw this path exists to prevent. The check and the
posting take a row lock on the transfer and then on that account, so two decisions arriving
together are serialised by the database and the second one sees the reduced balance.
`leave_unresolved` records the review and changes nothing. Both are idempotent: repeating a
decision on a settled transfer returns it unchanged and posts nothing. Both are audited with
the operator and note, and the original evidence is kept and extended, never deleted.

Authorization is separate from the scheduler's. The cron tick holds `INTERNAL_JOB_SECRET`
and may run work; it may not decide that money moved. A reconciliation needs a bearer token
from `RECONCILIATION_OPERATORS`, and the operator name recorded in the audit trail is the
one that token authenticates, never a name supplied in the request. Either endpoint is a
user route. There is no path from a webhook to a booking.

Tests: `tests/test_late_success_reconciliation.py`, including the regression review asked
for: unrelated merchant funds cannot trigger a restoration.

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
2. **A parked payout waits for a person, indefinitely.** Nothing about a
   `reconciliation_required` transfer resolves on its own, by design, because no provider
   call can establish that the specific collection account holds the money. The cost is
   operational: a parked case sits until somebody reviews it, and the cycle stays `partial`
   meanwhile. There is no SLA, alert or escalation on open cases yet.
3. **The reconciliation decision trusts the ledger for the collection account.** The check
   is that this account's own ledger balance covers the amount, which is the right scope
   (it is not another customer's money) but is still our record, not the provider's. A
   debit that never reached the ledger, such as a provider-side reversal we never received,
   would be invisible to it. The operator's evidence review is what covers that gap.
4. **`distributed_minor` is derived from a reference prefix** (`wallet:<cycle>:…`). It
   is correct and tested, but it couples the calculation to the reference format.
5. **No automatic reconciliation job against the provider** for transfers older than a
   day. The manual path exists (`verify_transfer`); an automated sweep is not built.
6. **Mixed fixed and percentage items in one rule** are validated (percentages must
   total 100 when used) but the combination is not exercised by a dedicated test.
7. **The downgrade refuses to run while a case is open.** That is the safe direction, but
   it means a rollback can be blocked by one parked transfer until somebody resolves it.
