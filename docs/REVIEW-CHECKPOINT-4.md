# Checkpoint 4: review dossier

For the Lead Software Engineer's review and the CEO's merge decision.
**Nothing here is new code.** This document assembles the evidence the review asks for,
with the exact test that proves each claim and the result of running it.

## 0. Git provenance, stated plainly

| Question | Answer |
|---|---|
| Which branch contains `6bc47f2` and `8a89bf8`? | `main` |
| Are both commits on a feature branch? | **No.** They were committed and pushed straight to `main` at 13:05 UTC on 15 December, about fifteen minutes before the branch workflow instruction arrived at 13:20 |
| Has a Pull Request been opened against `main`? | Yes, PR #1 (`docs/git-workflow`), but it covers only the workflow documentation. **The hardening commits are not covered by any PR** |
| Pull Request URL | https://github.com/omenkagodspower-eng/Pay-Split/pull/1 |

The branch `docs/git-workflow` contains those two commits only because it was created from
`main` afterwards; they are ancestors, not work developed there.

Per the instruction not to rewrite or force-push existing history, `main` is untouched at
`8a89bf8` and those commits stay as they are. They were never reviewed under this process.
This dossier is the review record for them, and it is delivered as a PR so the review
happens under the workflow.

Everything from here is on a branch.

**What this dossier is now.** Review asked for this record to be corrected once the
late-success defect was fixed properly. That fix is **PR #3**
(`fix/late-success-reconciliation`, head `9a9da31`), which is **open and unmerged**:
`main` is still `8a89bf8`. This dossier therefore describes two things separately and never
blends them:

* what `main` at `8a89bf8` does (sections 1 to 7, unchanged by PR #3);
* what PR #3 changes, and which claims in this dossier it supersedes (section 10).

PR #3's own evidence is in section 10: **208 passing** on real PostgreSQL 16 at 93% coverage,
with its concurrency proof deliberately split into two groups that are not evidence for each
other: **four** reconciliation-versus-reconciliation cases and **seven** money-movement cases.
Nothing in PR #3 is merged, and no provider has been called.

Where the two differ, the difference is stated rather than quietly overwritten.

## 1. Where each required review item lives

All of these are already on `main` in `6bc47f2` (the review is of that commit):

| Required item | File | What to read |
|---|---|---|
| Financial review | `docs/FINANCIAL-REVIEW.md` | 11 invariants, 5 defects, residual risks |
| Security review | `docs/SECURITY-REVIEW.md` | 6 findings and fixes, verified controls, residual risks |
| Provider integration status | `docs/PROVIDER-STATUS.md` | Four levels; all providers at level 2 |
| Deployment documentation | `docs/DEPLOYMENT.md` | Neon, Render, cron, webhooks, restart recovery |
| Demo documentation | `docs/DEMO.md` | Timed walkthrough and the questions it invites |
| Postman collection | `postman/PaySplit.postman_collection.json` | 43 requests, generated from the live schema |
| Test results | Section 5 below | Actual output, not a summary |
| Migration changes | Section 6 below | `0003_rate_limits`, additive and reversible |

## 2. Financial evidence, item by item

Every row was run individually; the results below are from those runs, not from the
aggregate suite.

### 2.1 Late success after a reversal — **superseded by PR #3**

**On `main` (`6bc47f2`):** a `transfer.failed` reverses the commitment, and a later
`transfer.success` for the same transfer restores it with a second transaction
(`recommit:<reference>`), so the transfer reads `success` and the ledger follows the
provider. Test: `test_a_success_after_a_reversal_restores_the_commitment` — PASS on `main`.

**Why that was not good enough.** Restoring the commitment debits the collection account,
which assumes the money is still there. On `main` that assumption is never checked. Review
also rejected the first attempt at checking it, which used Paystack's balance endpoint:
that endpoint reports a **merchant-wide** balance, not one per dedicated account, so it can
report another customer's cash as this customer's headroom.

**What PR #3 does instead** (`9a9da31`, open and unmerged):

* Paystack exposes no per-dedicated-account balance, so the position cannot be established
  from provider data at all. `available_balance()` was therefore **removed** from the
  provider protocol rather than left in place for a decision it cannot support.
* A late success **always** parks the transfer in `reconciliation_required`. Nothing is
  posted, no provider instruction is sent, and the funds stay counted as held.
* The evidence is recorded: the reason, the amount, that account's ledger balance at
  detection, the provider reference and transfer code, the commitment and reversal
  transaction ids, the conflicting event, and the time.
* Resolution is an explicit, audited decision through
  `POST /api/v1/internal/reconciliations/{id}`, guarded by an operator bearer token from
  `RECONCILIATION_OPERATORS`. It is not the scheduler's `X-Internal-Secret`, and the operator
  identity is the one that token authenticates, never a name in the body.
  `restore_commitment` posts the recommit and is refused (409) when the transfer's **own**
  collection account cannot cover it; `leave_unresolved` records the review and posts
  nothing. Both are idempotent and both keep the original evidence.
* The scheduler's automatic resolution loop is **deleted**, so no background job and no
  webhook can reach a booking on its own.

**Tests on the PR #3 branch (all PASS):** `test_a_late_success_is_parked_and_never_booked_automatically`;
`test_another_customers_money_cannot_trigger_a_restoration`;
`test_a_parked_transfer_records_the_evidence_and_the_conflict`;
`test_a_person_can_book_the_payout_once_the_case_is_reviewed`;
`test_the_same_decision_twice_posts_one_commitment`;
`test_booking_is_refused_when_the_collection_account_cannot_cover_it`;
`test_leaving_a_case_unresolved_posts_nothing_and_records_the_review`;
`test_the_scheduler_never_resolves_a_parked_transfer`.

The `main` test named above is replaced on that branch by
`test_a_success_after_a_reversal_is_parked_until_a_person_decides`, which asserts the new
contract end to end.

### 2.2 Duplicate failure callbacks

**Tests (all PASS):**

- `test_a_repeated_failure_webhook_reverses_only_once` — three failure callbacks with
  **different event ids**, so event deduplication cannot mask the problem; asserts exactly
  one reversal transaction and one restored balance.
- `test_a_reversal_never_posts_twice_even_called_directly` — calls the reversal path
  directly, bypassing webhooks entirely.
- `test_failed_transfer_webhook_returns_funds` — the funds actually land back.

**Three independent guards:** `reversal_transaction_id` short-circuits, the idempotency
key `reversal:<reference>` is unique in the database, and provider events are deduplicated
on event id before any handler runs.

### 2.3 Duplicate salary deposits

**Tests (all PASS):**

- `test_a_duplicate_salary_period_does_not_double_distribute`
- `test_second_salary_in_the_same_period_is_not_distributed`
- `test_duplicate_delivery_is_acknowledged_but_not_reprocessed` — the second delivery
  returns `duplicate: true` and does not move money
- `test_two_salaries_for_one_period_arriving_together_produce_one_cycle` — two threads,
  real database

**Guard:** unique `(user_id, period_key)` on `pay_cycles`, plus the event id unique
constraint, plus a savepoint so the losing writer reports the winner's row instead of
failing with a 500.

### 2.4 Duplicate idempotency keys

**Tests (all PASS):**

- `test_idempotency_key_returns_the_same_transaction`
- `test_the_same_idempotency_key_posted_twice_at_once_writes_one_transaction` — two
  threads racing the same key
- `test_creating_the_same_transfer_twice_yields_one_row`
- `test_reference_is_deterministic`

**Guard:** `ledger_entries.idempotency_key` is `unique=True`; `transfers.provider_reference`
is `unique=True` and derived as `uuid5(namespace, f"{cycle_id}:{item_key}")`, so the same
logical payout always produces the same reference.

### 2.5 Uncertain transfer responses

**Tests (all PASS):**

- `test_an_uncertain_transfer_is_verified_before_any_retry` — the initiate call count does
  not change while verification is attempted repeatedly
- `test_uncertain_outcome_is_verified_not_resent`
- `test_uncertain_outcome_is_committed_then_reversed_when_it_fails`

**Rule:** a timeout or 5xx is `UNKNOWN`, never `failed`. The money may have left, so the
commitment is posted and the status is `processing`. On the next pass `dispatch` calls
`verify_transfer` under the same reference: success settles it, pending keeps waiting, a
definitive "no such reference" is the only thing that permits re-sending, and a failing
verification means wait again.

### 2.6 Recovery after partial execution

**Tests (all PASS):**

- `test_stale_execution_is_recovered` — a claim held by a dead worker is reclaimed after
  `JOB_STALE_SECONDS`
- `test_fresh_claim_is_not_stolen`
- `test_concurrent_ticks_execute_a_cycle_once` — two ticks in parallel threads, one
  execution, one transfer
- `test_partial_failure_keeps_the_failed_half_in_the_collection_account`
- `test_repeat_execution_is_a_no_op`

**Design:** all scheduler state is in the `jobs` table, claimed with a unique insert and a
row lock. Nothing that matters is in memory, so a restart loses nothing and a crash
mid-split leaves `executing` rather than a half-written ledger.

### 2.7 Ledger reconciliation after reversal

**Tests (all PASS):**

- `test_whole_book_balances_after_a_full_flow` — the entire book sums to zero
- `test_cycle_reconciliation_detects_a_missing_posting`
- `test_a_tampered_wallet_balance_is_detected` — the cached projection is checked against
  the entries
- `test_pending_is_never_treated_as_paid`

**Design:** balances are derived from entries, never written. Every transaction must
balance before it is written (`_assert_balanced` refuses otherwise), and the collection
account must equal gross minus distributed.

### 2.8 How the system prevents paying an already-paid beneficiary twice

Seven layers, in the order they act:

1. **One row per logical payout.** `provider_reference = uuid5(cycle, rule item)` with a
   unique constraint. Executing a cycle twice cannot create a second transfer row; it
   returns the existing one. (`test_creating_the_same_transfer_twice_yields_one_row`)
2. **One execution per cycle.** The scheduler claims a cycle with a unique job row and a
   row lock. Two ticks, one execution. (`test_concurrent_ticks_execute_a_cycle_once`)
3. **One distribution per salary period.** Unique `(user_id, period_key)`. A second salary
   in the same period is not distributed. (`test_second_salary_in_the_same_period_is_not_distributed`)
4. **One posting per movement.** Every ledger entry carries a unique idempotency key
   (`payout:<reference>`, `reversal:<reference>`, `recommit:<reference>`), so a repeated
   call returns the original transaction instead of posting again.
5. **Terminal states are inert.** `dispatch` returns immediately for `success`, `failed`
   or `reversed`, whatever calls it. No code path can resend a settled or written-off
   payout. (`test_attempts_are_counted_and_bounded`)
6. **Uncertainty never becomes a resend.** An ambiguous response is verified before any
   retry, and a resend only happens when the provider says the reference does not exist,
   under the same reference. (`test_an_uncertain_transfer_is_verified_before_any_retry`)
7. **A reversal cannot double.** Reversals are guarded three ways
   (`test_a_repeated_failure_webhook_reverses_only_once`). A late success never books
   itself: it parks, and booking needs an explicit audited decision, so it cannot pay
   twice either (PR #3).

**Honest limit:** layers 1 to 7 guarantee *this system* never creates a second payout
instruction. Whether Paystack itself rejects a duplicate reference is documented provider
behaviour that has not been verified here, because no sandbox call has been made. That is
exactly the gap section 5 is about.

## 3. Security confirmations

| Requirement | Status | Evidence (all PASS) |
|---|---|---|
| Failed login attempts count toward rate limits | Confirmed | `test_login_is_throttled_per_account`; `test_the_correct_password_is_also_blocked_once_the_budget_is_spent`; `test_counters_survive_a_new_session`; `test_old_counters_are_purged` |
| KYC lookups are rate-limited | Confirmed | `test_kyc_checks_are_throttled_per_user`; `test_registration_is_throttled_per_address` |
| Sensitive information is protected | Confirmed | `test_logs_redact_secrets_by_key_fragment`; `test_logs_redact_identity_and_payment_data`; `test_logs_scrub_credentials_inside_free_text`; `test_one_users_resources_are_invisible_to_another`; `test_an_unverified_user_cannot_be_paid_out` |
| Webhook signatures are verified | Confirmed | `test_signature_is_checked_against_the_raw_body`; `test_missing_signature_is_rejected`; `test_reformatted_body_breaks_the_signature`; `test_rejected_webhook_is_not_stored` |
| Credentials are not committed | Confirmed | Scan below |
| Production errors do not expose sensitive information | Confirmed | `test_an_unhandled_error_leaks_nothing`; `test_every_response_carries_a_request_id`; `test_domain_errors_keep_their_shape`; `test_unknown_route_is_a_clean_404` |

**A correction to the record.** The first version of the limiter shared the request
transaction, so a rejected login rolled back the counter that was supposed to record it:
the throttle never fired for exactly the attempts that mattered. The count is now
committed in its own short transaction, and
`test_login_is_throttled_per_account` fails if that regresses.

### Credential scan

```
$ git grep -nIE "sk_live_[A-Za-z0-9]{10,}|sk_test_[A-Za-z0-9]{10,}|re_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN .*PRIVATE KEY" -- . ':!docs' ':!.env.example'
tests/test_security.py:248  "paystack_secret_key": "sk_test_abcdefgh12345"
tests/test_security.py:276  "provider rejected key sk_live_abc12345678 for ada"
tests/test_security.py:277  assert "sk_live_abc12345678" not in payload["message"]

$ git check-ignore -v .env
.gitignore:53:.env    .env

$ git ls-files | grep -E '(^|/)\.env$'
(none)
```

The three hits are synthetic strings inside the tests that prove redaction works; they are
not credentials and cannot authenticate anything. No `.env` file is tracked, and no
workflow echoes a secret: `scheduler.yml` prints only the message "…is not configured;
skipping".

## 4. Provider status

Unchanged and deliberately conservative.

| Provider | Level | Not claimed |
|---|---|---|
| Paystack | 2 of 4 — implemented and unit-tested against a mock transport | Not sandbox-connected, not verified |
| Dojah | 2 of 4 | Not sandbox-connected, not verified |
| Resend | 2 of 4 | Not sandbox-connected, not verified |

No request has been sent to any of them from this repository. "Fully integrated" is not
claimed anywhere in the code or documentation, and `docs/PROVIDER-STATUS.md` lists exactly
what is needed to move each one to level 3.

## 5. Test results

**These are `main` at `8a89bf8`.** PR #3's numbers are in section 10, measured separately.

```
$ python -m ruff check .
All checks passed!

$ python -m pytest -q          # full suite, real PostgreSQL 16
178 passed, 0 failed, 0 skipped

$ python -m pytest --cov=app --cov-report=term -q
TOTAL   3042   215   93%

$ alembic upgrade head && alembic downgrade -1 && alembic upgrade head
upgrade head: exit=0
downgrade -1: exit=0
upgrade head: exit=0
```

CI on the branch head: `test` — success.

The 40 individual evidence runs behind sections 2 and 3 were executed one node at a time;
all 40 passed.

## 6. Migrations

| Revision | Purpose | Reversible |
|---|---|---|
| `0001_initial` | 19 tables, BIGINT minor units with checks, unique constraints | Yes |
| `0002_execution` | KYC check type, cycle execution bookkeeping, transfer reversal link | Yes |
| `0003_rate_limits` | `rate_limit_counters` | Yes |

All three are on `main` and additive. The round trip above (up, down one, up) was run on a
fresh PostgreSQL 16 instance for this review.

**PR #3 adds `0004_reconciliation`** (not on `main`): it widens `transfers.status` from 16
to 32 characters and adds `transfers.reconciliation_detail` (JSONB). Its `downgrade()`
**refuses to run** while any transfer is parked in `reconciliation_required`, because both
destructive alternatives (writing the status off as `failed`, dropping the detail) delete
the record of a payout nobody has accounted for. Two tests prove the refusal and the clean
path. That makes `0004` conditionally reversible rather than unconditionally reversible,
which is a deliberate exception to the pattern above.

## 7. Deployment preparation

Prepared and committed, and **not deployed**:

| Item | State |
|---|---|
| `Dockerfile` | Written, non-root user. **Image build not verified: no Docker daemon in this environment** |
| `scripts/start.sh` | Migrates then serves |
| `render.yaml` | Docker service, `/health/ready` health check, generated secrets |
| `.github/workflows/scheduler.yml` | 10-minute tick, also keeps a free instance warm |
| `docs/DEPLOYMENT.md` | Neon, Render, cron, webhooks, restart recovery, troubleshooting |
| Preflight script | `scripts/preflight.py` — **PR #4, not on `main`**: checks configuration, migration head and required tables, prints no secret values |

No live deployment is claimed, and no endpoint has been tested against a deployed
instance. It stays blocked until a Neon project and a Render service exist, both of which
require the owner's account.

## 8. Known limitations

1. No provider is verified. All three sit at level 2.
2. No live deployment exists. The Dockerfile build is unverified.
3. A permanently ambiguous transfer stays `processing` on a backoff and needs a human to
   reconcile it. Writing it off automatically could pay twice, so it does not.
4. **A late success assumes the funds are still in the collection account** on `main`. PR #3
   removes the assumption: it parks the transfer instead of booking it, and only an
   explicit audited decision books it. The remaining limitation after PR #3 is operational:
   a parked case waits for a person indefinitely, there is no alert on open cases, and the
   decision checks the ledger for that account rather than a provider balance (no
   per-account balance exists).
5. The "1 approving review" rule cannot be satisfied with one owner account, because
   GitHub forbids approving your own PR. A second collaborator with write access is
   needed; the CEO bypass is the documented fallback after both approvals.
6. The two briefs referenced in the original assignment were never supplied. Delivery
   proceeded from the requirements restated in chat.

## 9. Approval status

This PR is **open and unmerged**. It will not be merged by its author. It awaits Lead
Software Engineer review and CEO approval, in that order, per `docs/GIT-WORKFLOW.md`.

## 10. PR #3: measured results, and exactly what it supersedes

Measured on `fix/late-success-reconciliation`, on real PostgreSQL 16. The numbers below were
run at `435d463`, which is the code under review; the head is `9a9da31` and its only
difference is the documentation commit on top (`docs/FINANCIAL-REVIEW.md`). These numbers are
**not** `main`'s, and `main` has not moved: it is still `8a89bf8`.

```
$ python -m ruff check .
All checks passed!

$ python -m pytest -q
208 passed, 0 failed, 0 skipped

$ python -m pytest tests/test_late_success_reconciliation.py -q
23 passed

$ python -m pytest tests/test_money_concurrency.py -q
7 passed

$ python -m pytest --cov=app --cov-report=term -q
TOTAL   3196   226   93%

$ alembic upgrade head && alembic downgrade -1 && alembic upgrade head
upgrade head: exit=0
downgrade -1: exit=0
upgrade head: exit=0
```

| This dossier said | Status after PR #3 |
|---|---|
| 2.1 "a late success restores the commitment" | **Superseded.** It parks the transfer; booking needs an explicit audited decision |
| 2.1 test `..._restores_the_commitment` | **Replaced** by `..._is_parked_until_a_person_decides` |
| 6 "`0003_rate_limits` is the head" | **Superseded on that branch** by `0004_reconciliation`, whose downgrade refuses while a case is open |
| 8.4 "a re-commit assumes the funds are there" | **Superseded.** Nothing re-commits automatically; the assumption is gone |
| 1 "Postman collection: 43 requests" | 43 on `main`; **45** on the PR #3 branch, regenerated from the live schema with the two reconciliation endpoints |
| 5 "178 tests" | 178 on `main`; **208** on the PR #3 branch |

Four review rounds changed PR #3 after the first version, and this record follows them:

* **Concurrency, decisions only.** The first lock covered reconciliation alone: the balance
  check and the posting hold a row lock on the transfer and then on its collection account,
  so two decisions cannot both spend the same money. Three of the four
  reconciliation-versus-reconciliation tests were confirmed to fail with the lock removed
  (the fourth pins idempotency, which does not depend on it), and that falsification is the
  only way to know a test exercises the lock rather than merely the outcome.
* **Authority.** Reconciliation no longer accepts `X-Internal-Secret`, and no longer takes
  an operator name from the request. It requires a bearer token from
  `RECONCILIATION_OPERATORS`, and the audit trail records the identity that token
  authenticates. The scheduler keeps its secret for running work and is refused here.
  Neither internal endpoint is a user route.
* **Concurrency, every money-out path.** The lock above was too narrow: ordinary split
  execution still checked and moved collection funds without it, so a split and a decision
  could compete. Every debit of a collection account now takes the same lock, before it reads
  the balance, and the payout commitment is a reservation posted under that lock *before* the
  provider call, with the call made after the commit. A retry re-takes the funds it returned
  and refuses to send when the account no longer covers them. This is a second, separate
  group of tests: `tests/test_money_concurrency.py`, seven cases, distinct from the four
  reconciliation-versus-reconciliation cases above. Removing the execution lock fails three
  of them, removing the retry reservation fails two more, and sending while still holding the
  lock fails a probe that takes the account row with `FOR UPDATE NOWAIT` during the provider
  call. The lock is released before every network call, by commit, so a webhook reversal is
  never queued behind a payout in flight.

The two groups are deliberately separate, because they prove different things: the
reconciliation cases prove two *decisions* serialise, the money-movement cases prove
*any* two spenders serialise. Neither group is evidence for the other.

What PR #3 does **not** change: no provider has been called, all three providers stay at
level 2, and no deployment exists. Sections 3, 4 and 7 stand as written.

**Remaining financial limitations after PR #3**, stated so they are not mistaken for solved:

1. A parked payout waits for a person, indefinitely, by design. There is no alert or
   escalation on open cases, and the cycle stays `partial` while one is open.
2. The decision checks the transfer's own collection account **ledger** balance. That is
   the right scope, but it is our record rather than the provider's: a provider-side
   movement we never received is invisible to it. The operator's evidence review covers
   that gap, and the endpoint refuses to proceed without one.
3. A rollback can be blocked by one parked transfer until somebody resolves it.
4. `restore_commitment` is refused, never queued: a case whose account cannot cover it
   stays parked until the funds position changes or somebody abandons the case explicitly.
5. A reservation is held until the attempt settles, so a provider that never answers keeps
   that money reserved while the transfer is `processing`. That is the safe direction, but it
   does reduce what other cycles can spend meanwhile, and one busy collection account
   serialises its own payouts.
6. `RECONCILIATION_OPERATORS` is a static list of tokens in the environment. Revoking one
   means redeploying, and there is no rotation schedule, no expiry and no per-decision
   second approver. It identifies the operator; it does not implement dual control.
