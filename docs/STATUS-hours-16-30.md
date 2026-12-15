# Status report — Hours 16–30

**Commit:** `490ccda` on `omenkagodspower-eng/Pay-Split` (`main`)
**CI:** green — lint, migrations, 144 tests
**Deadline:** 17 December 2026, 11:42 UTC — on track

---

## 1. What was built

| Requirement | Where | State |
|---|---|---|
| KYC initiation | `app/services/kyc_service.py`, `app/api/v1/kyc.py` | Done |
| BVN and NIN verification | `kyc_service.verify_bvn` / `verify_nin` | Done |
| Liveness | `kyc_service.start_liveness`, `complete_liveness` | Done |
| Signed webhook processing | `app/api/v1/webhooks.py`, `webhook_service.py` | Done |
| Verification status tracking | `kyc_verifications`, `users.kyc_tier` | Done |
| Disbursement limits | `app/services/limits.py` enforced in `execution_service` | Done |
| Paystack sandbox adapter | `app/providers/paystack.py` | Written, unit-tested |
| Collection accounts | `app/services/collection_service.py` | Done |
| Salary deposits and recognition | `collection_service.record_inflow` | Done |
| Transfer recipients and disbursements | `transfer_service` | Done |
| Transfer status tracking | `transfers`, `transfer_service.dispatch` | Done |
| Split execution engine | `app/services/execution_service.py` | Done |
| Duplicate-payment protection | 4 independent layers (below) | Done |
| Failure handling | reversal postings, retries, fault-injecting fake | Done |
| Database-backed scheduler | `app/services/scheduler.py`, `/internal/jobs/tick` | Done |
| Comprehensive tests | `tests/` | 144 tests, 92% coverage |

Diff: **39 files, +5,139 / −133**.

## 2. Schema and migrations

`0002_execution` (additive, reversible, round-tripped in a scratch database):

- `kyc_verifications.check_type` — which check an attempt was (bvn/nin/liveness).
- `pay_cycles.execution_started_at`, `pay_cycles.attempts` — so a worker that dies
  mid-execution is recognisable as stale instead of blocking the cycle.
- `transfers.reversal_transaction_id` — links a failed payout to the transaction
  that returned the funds.

No column changed shape; no data is rewritten.

## 3. Endpoints added (15 of 42 total operations)

```
GET  /api/v1/kyc/status
POST /api/v1/kyc/verifications/bvn
POST /api/v1/kyc/verifications/nin
POST /api/v1/kyc/verifications/liveness
GET  /api/v1/kyc/verifications
POST /api/v1/collection-account
GET  /api/v1/collection-account
GET  /api/v1/pay-cycles
GET  /api/v1/pay-cycles/{cycle_id}
GET  /api/v1/pay-cycles/{cycle_id}/reconciliation
GET  /api/v1/transfers
POST /api/v1/webhooks/paystack
POST /api/v1/webhooks/dojah
POST /api/v1/internal/jobs/tick
GET  /api/v1/internal/jobs/status
```

## 4. Safety properties, and how each is proven

| Property | Mechanism | Test |
|---|---|---|
| A user cannot verify themselves | flags set only from provider results | `test_client_cannot_claim_verification`, `test_wrong_bvn_does_not_verify` |
| An unsigned webhook moves nothing | HMAC-SHA512 over raw body, 401, event not stored | `test_signature_is_checked_against_the_raw_body`, `test_rejected_webhook_is_not_stored` |
| A re-serialised body fails | verification takes bytes, not a model | `test_reformatted_body_breaks_the_signature` |
| A replayed event is inert | unique `provider_event_id` | `test_duplicate_delivery_is_acknowledged_but_not_reprocessed` |
| The same salary cannot be split twice | unique `(user_id, period_key)` | `test_second_salary_in_the_same_period_is_not_distributed` |
| Retries cannot double-pay | deterministic `uuid5` reference, reused on every attempt | `test_attempts_are_counted_and_bounded` |
| An uncertain outcome is not resent | verify before resend; `unknown` ≠ `failed` | `test_uncertain_outcome_is_committed_then_reversed_when_it_fails` |
| A failed payout returns its funds | second, auditable reversal transaction | same test |
| Two workers cannot execute one cycle | unique job run key + `FOR UPDATE SKIP LOCKED` | `test_concurrent_ticks_execute_a_cycle_once` |
| A dead worker does not strand a cycle | stale-claim recovery | `test_stale_execution_is_recovered` |
| The books balance | `sum(all balances) == 0`; cycle vs collection reconciliation | `tests/test_reconciliation.py` |
| An unverified user is never paid out | limits checked before the first posting | `test_unverified_user_salary_is_not_disbursed` |
| Rounding never loses a kobo | largest-remainder allocation | `test_rounding_never_loses_or_invents_a_kobo` |

## 5. Tests

- **144 tests** (was 67), **92% statement coverage**, ruff clean, real PostgreSQL.
- New suites: `test_kyc.py`, `test_collection_accounts.py`, `test_webhooks.py`,
  `test_split_execution.py`, `test_transfers.py`, `test_scheduler.py`,
  `test_reconciliation.py`, `test_provider_adapters.py`.
- The adapter suite runs against `httpx.MockTransport`: it proves request shape and
  response mapping, **not** that the sandboxes work.

## 6. Defects found and fixed while building

1. **Amount units were wrong.** The first draft of the Paystack adapter converted kobo
   to naira, but Paystack speaks kobo. Every payout would have been 100× too small and
   every recognised salary 100× too large. Fixed before any transfer path existed; the
   regression is now pinned by `test_transfer_amount_is_sent_in_kobo`.
2. **The credentials guide claimed a `whsec_` webhook secret.** Paystack signs with the
   secret key; there is no such value. Corrected, with the separate-secret variable
   kept only as an optional override.
3. **A terminal transfer could be resent.** `dispatch` now refuses to act on a
   successful, failed or reversed transfer, whatever calls it.
4. **Cycle status was too optimistic.** A cycle whose payout was still awaiting
   confirmation reported `completed`. It now reports `partial` until every transfer
   settles, and a replayed failure webhook downgrades it.
5. **A provider failure lost its audit trail.** The KYC attempt is now committed before
   the error is raised, so failed attempts survive the request rollback.

## 7. Not done, and not claimed

- **No live integration.** No call has been made to Paystack, Dojah or Resend. The
  adapters are unverified against the sandboxes; that needs keys only you can create.
- **Paystack test transfers always succeed**, so failure, retry and reversal are tested
  with a fault-injecting fake and must be re-verified against live behaviour.
- **The Dojah webhook header name** (`X-Dojah-Signature`) is an assumption to confirm in
  the dashboard.
- Not yet built: Postman collection, demo script, deployment to Render/Neon.

## 8. Blockers needing you

1. Paystack **test** secret key → `PAYSTACK_SECRET_KEY`.
2. Dojah sandbox `AppId` and secret → `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`.
3. Resend API key and a verified sender → `RESEND_API_KEY`, `EMAIL_FROM`.
4. Neon project and Render service, both under your own accounts.
5. The two referenced briefs.

Steps for each are in `docs/CREDENTIALS-SETUP.md`. Nothing here needs a password or a
fabricated identity, and no key belongs in the repository.

## 9. Deadline estimate

About 5 hours elapsed of 48; roughly 42 hours remain before 17 December 11:42 UTC.
Hours 30–40 (hardening, deployment, Postman collection, demo) fit comfortably in the
remaining window, with the final buffer intact. The one thing that could compress the
buffer is sandbox verification, which cannot start until the keys exist.
