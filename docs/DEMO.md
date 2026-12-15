# Demonstration: 3–5 minutes

Everything below runs against `PROVIDER_MODE=fake`, so no bank account, no sandbox key
and no network call to Paystack or Dojah is involved. The signed callbacks are produced
by the script itself. **Say that out loud at the start**, and say it again for the
failure scenario, which is injected rather than produced by a provider.

```bash
BASE_URL=http://localhost:8000 INTERNAL_JOB_SECRET=<your value> ./scripts/demo.sh
```

The script prints every request and response. The figures in brackets below are what
appears, and each one is read back from the API, not asserted by the script.

## Run order

| # | Step | What it shows | Time |
|---|---|---|---|
| 1 | `GET /health/ready` | The service is up and the database answers | 10 s |
| 2 | Register + log in | Argon2id hashing, 15-minute access token, `/auth/me` | 20 s |
| 3 | Wallets | Main and savings wallets are created at registration; a third can be added | 20 s |
| 4 | Collection account | A dedicated account exists for the salary to land in | 20 s |
| 5 | KYC: BVN, NIN, liveness | Tier moves from `none` to `full` only after a signed liveness callback; limits appear | 40 s |
| 6 | Beneficiary | Name is resolved with the bank before the account can be paid | 20 s |
| 7 | Split rule | 60% beneficiary / 40% savings, plus a preview of ₦450,000 | 30 s |
| 8 | Salary arrives | A signed `charge.success` callback; the response says `processed` | 20 s |
| 9 | Automatic split | The cycle is `completed`; one transfer, `success`, with a deterministic reference | 20 s |
| 10 | Balances and reconciliation | Collection account ₦0.00, savings ₦180,000.00, `balanced: true` | 30 s |
| 11 | Scheduler tick | Idempotent: run it twice, nothing happens the second time | 20 s |
| 12 | Simulated failure | A signed `transfer.failed` returns ₦270,000 to the collection account and marks the cycle `partial` | 30 s |

## What to point at

* **Step 5.** Before the signed callback the user is `unverified` and `can_disburse` is
  false. A user cannot verify themselves by sending a flag; only the provider result
  moves the tier.
* **Step 9.** The transfer reference (`pst_…`) is derived from the cycle and the rule
  item, so every retry is the same transfer at the provider. Show it once; it is the
  reason a retry cannot become a second payment.
* **Step 10.** The collection account is exactly zero and reconciliation says `balanced`.
  The numbers come from ledger entries, not from a cached column.
* **Step 12.** The cycle becomes `partial` and `distributed_minor` drops back to
  ₦180,000.00, because the failed payout was reversed with a second ledger transaction
  rather than by editing the first.

## Questions worth having answers ready for

**"What happens if Paystack times out?"**
The transfer is marked `processing` and the money is committed, because it may have
left. The next pass verifies under the same reference instead of sending again. It is
never assumed failed, and never assumed paid.

**"What if the same webhook arrives twice?"**
Acknowledged with `duplicate: true` and not reprocessed. The event id is unique in the
database, and even without that the salary period and the transfer reference are unique.

**"What if two workers pick up the same cycle?"**
One wins a unique job claim and a row lock; the other sees nothing and moves on. There
is a test that runs two ticks in parallel threads and asserts a single execution.

**"What if the process dies mid-split?"**
The cycle stays `executing`. After `JOB_STALE_SECONDS` the next tick reclaims it. The
ledger has no half-written transaction, because every posting is in one transaction.

**"Is this verified against Paystack?"**
No. Adapters are implemented and unit-tested against a mock transport. No sandbox call
has been made, and Paystack's sandbox cannot fail a transfer, which is why the failure
path is demonstrated with an injected callback.

## Pre-flight checklist

1. `pytest` is green (178 tests).
2. `alembic upgrade head` has been applied to the database the demo uses.
3. `PROVIDER_MODE=fake` and `INTERNAL_JOB_SECRET` set.
4. Port 8000 free, or pass `BASE_URL`.
5. Terminal font large enough for a screen share; the script prints JSON with indentation.
