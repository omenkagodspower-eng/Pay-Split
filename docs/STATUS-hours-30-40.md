# Checkpoint 4 — Hours 30–40

**Period:** 2026-12-15, final hardening and deployment preparation
**Deadline:** 17 December 2026, 11:42 UTC (unchanged, 46 hours remaining at this report)
**Repository:** https://github.com/omenkagodspower-eng/Pay-Split
**Commits:** `6bc47f2` (code, docs, Postman, demo), plus this report

## Verdict

The financial engine review, security hardening, documentation and demonstration are
complete and pushed. **The live deployment is blocked and no provider is verified.**
Neither is a code problem: both need accounts and sandbox keys that only the owner can
create, because creating them requires the owner's identity and business details.

| Item | State |
|---|---|
| Financial engine review with regression tests | Done |
| Security hardening | Done |
| Provider integration status labelling | Done (`docs/PROVIDER-STATUS.md`) |
| Render/Neon deployment preparation | Done (`docs/DEPLOYMENT.md`, `render.yaml`, cron) |
| OpenAPI + Postman matching the real API | Done, generated from the schema |
| 3–5 minute demonstration | Done and executed end to end |
| Full PostgreSQL suite | 178 passed, 0 failed, 93% coverage, ruff clean |
| Live deployment | **Blocked: no Render or Neon account** |
| Sandbox verification of Paystack / Dojah / Resend | **Blocked: no keys** |

## 1. What changed in this period

```
36 files changed, 4344 insertions(+), 36 deletions(-)
```

### Financial review

Full detail in `docs/FINANCIAL-REVIEW.md`. Eleven invariants, each with a test that
fails if the behaviour regresses.

**Defect found and fixed in this period.** A `transfer.success` arriving after a
`transfer.failed` set the transfer to `success` while the reversal had already returned
the funds to the collection account. The books said the beneficiary had been paid, the
collection account said otherwise, and because `dispatch` skips successful transfers,
nothing ever retried. The commitment is now restored with a second ledger transaction
(`recommit:<reference>`) so the books follow the provider, and the conflict is written to
the audit log with both transaction ids. Test:
`test_a_success_after_a_reversal_restores_the_commitment`.

**Second defect.** Two deliveries of the same salary, or two writers sharing an
idempotency key, could both pass the existence check and then hit the unique constraint,
returning a 500 and, for a salary, leaving the event unprocessed. Both inserts now run
inside a savepoint and the loser re-reads the winner's row. Three tests cover the
concurrent paths, including two that run threads against the real database.

### Security review

Full detail in `docs/SECURITY-REVIEW.md`.

| Finding | Fix |
|---|---|
| No rate limiting on login, registration, reset or KYC | Database-backed fixed window, counters committed separately |
| Rate-limit counters rolled back on failed requests | Own transaction: a rejected attempt now consumes budget |
| Two error shapes (`detail` vs `code`/`message`) | One handler for validation, one for domain errors, one for crashes |
| Unhandled errors returned a bare 500 | JSON with `code`, `message`, `request_id`; no internals |
| Log redaction matched exact key names only | Fragment matching plus credential patterns inside free text |
| `/health` did not prove the database worked | `/health/ready` runs `SELECT 1`; blueprint checks it |

Sensitive routes are now limited: login per address (10/15 min) and per account
(5/15 min), registration 10/15 min, password reset 5/15 min, KYC 20/15 min per user. The
account limit applies even with the correct password, so an attacker cannot tell a hit
from a miss.

### Documentation

| File | Lines | Contents |
|---|---|---|
| `docs/FINANCIAL-REVIEW.md` | 112 | Invariants, five defects, residual risks |
| `docs/SECURITY-REVIEW.md` | 100 | Six findings, verified controls, residual risks |
| `docs/PROVIDER-STATUS.md` | 73 | Four-level model, current level per provider |
| `docs/DEPLOYMENT.md` | 145 | Neon, Render, cron, webhooks, restart recovery, troubleshooting |
| `docs/DEMO.md` | 76 | Timed walkthrough and the questions it invites |
| `postman/*.json` | 1763 | Collection (43 requests) and environment |
| `scripts/build_postman.py` | 339 | Generator, so the collection cannot drift |
| `scripts/demo.sh` | 147 | End-to-end demonstration |

The Postman collection is generated from `app.openapi()` rather than written by hand:
every one of the 43 operations appears with the same parameters, and request bodies come
from the same examples the documentation shows. Login stores the access token in a
collection variable; creating a wallet, beneficiary, rule or collection account stores
its id for the next request.

The API documentation also gained named webhook payload examples (a real
`charge.success` and a `transfer.failed`), and every operation now documents the same
eight error responses.

## 2. Evidence

### Test suite

```
178 passed, 0 failed, 0 skipped
93% statement coverage
ruff: All checks passed
real PostgreSQL (not SQLite) for every run
```

New in this period:

| File | Tests collected | Focus |
|---|---|---|
| `tests/test_financial_review.py` | 6 | Invariants, reversals, retries, rounding, duplicate prevention |
| `tests/test_concurrency.py` | 3 | Two threads against the real database |
| `tests/test_security.py` | 17 | Throttling, error disclosure, log redaction, authorization |
| `tests/test_pay_cycles_api.py` | 6 | History, detail, reconciliation |

**Correction.** The first version of this table said 25, 6 and 21 for the first three
files. Those counts were wrong. The figures above are the collected counts from
`pytest --collect-only`, and the 178 total was and remains correct. Per-file collection
for the whole suite: auth 11, authorization 2, beneficiaries 6, collection accounts 6,
concurrency 3, fake provider 4, financial review 6, health 2, KYC 12, ledger 7, limits 4,
pay cycles 6, provider adapters 18, reconciliation 4, scheduler 10, security 17, split
engine 15, split execution 11, split rules 9, transfers 7, wallets 7, webhooks 11.

### The eight scenarios that were asked for

| Scenario | Test | Result |
|---|---|---|
| Two concurrent scheduler executions | `test_concurrent_ticks_execute_a_cycle_once` | pass — one execution, one transfer |
| Duplicate webhook delivery | `test_the_same_webhook_delivered_twice_at_once_creates_one_cycle` | pass — one cycle, second reports duplicate |
| Duplicate transfer prevention | `test_attempts_are_counted_and_bounded`, `test_creating_the_same_transfer_twice_yields_one_row` | pass |
| Failed payout reversal | `test_a_repeated_failure_webhook_reverses_only_once` | pass — one reversal across three callbacks |
| Recovery after a restart | `test_stale_execution_is_recovered` | pass — stale claim reclaimed |
| Reconciliation after partial failure | `test_partial_failure_keeps_the_failed_half_in_the_collection_account` | pass — balanced, remainder visible |
| Exact allocation | `test_rounding_never_loses_or_invents_a_kobo` | pass — largest remainder, exact to the kobo |
| Authorization boundaries | `test_one_users_resources_are_invisible_to_another` | pass — 404, not 403 |

### Demonstration, actually executed

`scripts/demo.sh` was run against a local server and a throwaway PostgreSQL. Real output:

```
8. Salary arrives (signed charge.success, ₦450,000.00)
   {"status":"ok","outcome":"processed","duplicate":false,
    "detail":{"status":"completed","distributed_minor":45000000}}

9. Split executed
   beneficiary transfer 27000000 kobo  success  pst_deeabea8…
   savings wallet       18000000 kobo

10. Balances and reconciliation
   collection account  balance_minor = 0
   savings wallet      balance_minor = 18000000
   reconciliation      {"balanced": true, "collection_balance_minor": 0,
                        "expected_collection_balance_minor": 0}

12. Simulated failure (injected transfer.failed)
   collection account  balance_minor = 27000000
   cycle status        partial, distributed_minor = 18000000
```

The figures are read back from the API, not asserted by the script. Step 12 is labelled
as simulated in the output itself.

## 3. Provider status

| Provider | Level | Meaning |
|---|---|---|
| Paystack | 2 of 4 | Implemented and unit-tested against a mock transport. No sandbox call made |
| Dojah | 2 of 4 | Same |
| Resend | 2 of 4 | Same |

No provider is marked sandbox-connected or verified, because no request has been sent to
any of them. Paystack's sandbox cannot fail a transfer, so the failure, retry and reversal
paths are demonstrated with a fault-injecting fake and labelled as simulated.

## 4. Deployment status

Prepared and committed: `Dockerfile`, `scripts/start.sh` (migrate then serve),
`render.yaml` (docker service, `/health/ready`, generated secrets),
`.github/workflows/scheduler.yml` (10-minute tick, also keeps a free instance warm),
`docs/DEPLOYMENT.md` (steps, free-tier behaviour, restart recovery, troubleshooting).

**Live deployment: blocked.** It needs a Neon project and a Render service, both of which
require the owner's account. No credential exists in this environment, and none may be
created here.

## 5. Deadlines

| Time (UTC) | Remaining | Plan |
|---|---|---|
| 15 Dec 13:30 | 46 h | This report |
| 16 Dec | ~30 h | Credentials and accounts, then sandbox verification of each provider in order: Resend, Dojah, Paystack |
| 17 Dec 03:42 | 8 h | Final verification window opens: deployment check, fixes, documentation, demonstration, delivery |
| 17 Dec 11:42 | 0 h | Deadline |

The last 8 hours stay reserved, as agreed. Nothing in this period consumed them.

## 6. Blockers

1. **No sandbox keys.** `PAYSTACK_SECRET_KEY`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`,
   `RESEND_API_KEY` and `EMAIL_FROM`. Until these exist, no provider can move past level 2
   and no live integration can be demonstrated.
2. **No Neon or Render account.** Live deployment cannot start. Steps are written and the
   configuration is ready.
3. **Two briefs referenced in the original assignment were never provided.** They have
   not blocked delivery, because the requirements were restated in full in chat. If they
   contain additional acceptance criteria, they should be supplied before the final
   verification window.

## 7. What I would do next, in order

1. You create the five keys and two accounts (30–45 minutes, `docs/CREDENTIALS-SETUP.md`).
2. I deploy, then verify each provider at level 3, starting with Resend because it cannot
   move money.
3. I capture one real Paystack callback and one real Dojah liveness callback, and only
   then change the status table.
4. Final pass: re-run the suite on the deployed database, update the demo with real
   figures, deliver.

Until step 1 happens, further work here would be polish rather than progress.
