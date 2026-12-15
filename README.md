# PaySplit API

PaySplit is a **salary distribution platform**. A user's salary lands in a dedicated
collection account; PaySplit distributes it automatically according to rules the user
configures (fixed amounts, percentages, savings), and records every movement in a
balanced double-entry ledger.

This repository is the backend API only, built for separate web and mobile clients.

- **Docs (Swagger):** `<base-url>/docs`
- **OpenAPI JSON:** `<base-url>/openapi.json`

---

## Status

| Area | State |
|---|---|
| Auth, wallets, beneficiaries, split rules | Implemented, tested |
| Split calculator (fixed + percentage, exact rounding) | Implemented, tested |
| Double-entry ledger, idempotent postings, invariants | Implemented, tested |
| KYC: BVN, NIN, liveness, tier enforcement | Implemented, tested (fake provider) |
| Collection accounts, salary recognition | Implemented, tested (fake provider) |
| Split execution, payouts, retries, reversal | Implemented, tested (fake provider) |
| Webhooks: signature verification, dedupe | Implemented, tested |
| Scheduler: DB-backed claims, concurrency, recovery | Implemented, tested |
| Notifications (transactional outbox + email) | Implemented, tested (fake provider) |
| Rate limiting, error contract, log redaction | Implemented, tested |
| Paystack / Dojah / Resend adapters | Written and unit-tested against a mock transport; **never run against a real sandbox** (no keys exist here) |
| OpenAPI, Postman collection, demo script | Complete, generated from the live schema |
| Deployment to Render + Neon | Configured and documented; **not deployed** (no accounts) |

**178 tests, 93% statement coverage, ruff clean, run against real PostgreSQL.**
Three migrations (`0001_initial`, `0002_execution`, `0003_rate_limits`) apply cleanly
and roll back.

### Where to read next

| Document | Contents |
|---|---|
| `docs/FINANCIAL-REVIEW.md` | Ledger invariants, defects found, residual risks |
| `docs/SECURITY-REVIEW.md` | Findings, fixes, and what was already correct |
| `docs/PROVIDER-STATUS.md` | The four levels of integration, and where each provider stands |
| `docs/DEPLOYMENT.md` | Render + Neon steps, restart recovery, troubleshooting |
| `docs/DEMO.md` | The 3–5 minute walkthrough and the questions it invites |
| `docs/CREDENTIALS-SETUP.md` | Exactly how to create the sandbox keys and accounts |
| `docs/STATUS-hours-30-40.md` | Checkpoint 4 report |
| `docs/GIT-WORKFLOW.md` | Branch, PR and merge rules (mandatory from 15 Dec) |

### What is not verified

No call has ever been made to Paystack, Dojah or Resend from this repository. The
adapters are tested for request shape and response mapping only. Nothing in this
project should be described as a working live integration until a sandbox key is
configured and a real transfer is observed.

---

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

cp .env.example .env
# set DATABASE_URL and JWT_SECRET:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"

alembic upgrade head
uvicorn app.main:app --reload
```

Open <http://localhost:8000/docs>.

### Tests

```bash
pytest                                      # starts a throwaway PostgreSQL (pgserver wheel)
PAYSPLIT_TEST_DATABASE_URL=postgresql+psycopg://... pytest   # or use an existing database
pytest --cov=app --cov-report=term-missing
ruff check .
```

The suite never touches the network: providers are deterministic fakes, and the
adapters are exercised through an `httpx.MockTransport`.

---

## Configuration

Every value comes from the environment; nothing is hardcoded. See `.env.example`.

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | `postgresql+psycopg://…` (Neon: pooled host, `sslmode=require`) |
| `JWT_SECRET` | yes | ≥ 32 characters; the app refuses to boot without it |
| `APP_ENV` | no | `development` \| `test` \| `production` |
| `PROVIDER_MODE` | no | `fake` (default, no network) or `live` |
| `PAYSTACK_SECRET_KEY` | live only | Paystack **test** secret key |
| `PAYSTACK_WEBHOOK_SECRET` | live only | optional separate signing secret; falls back to the secret key |
| `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` | live only | Dojah sandbox keys |
| `RESEND_API_KEY`, `EMAIL_FROM` | live only | Transactional email |
| `INTERNAL_JOB_SECRET` | live only | Shared secret for `POST /internal/jobs/tick` |
| `TRANSFER_MAX_ATTEMPTS` | no | default 3 |
| `TRANSFER_RETRY_BACKOFF_SECONDS` | no | default 60, multiplied by the attempt number |
| `JOB_STALE_SECONDS` | no | default 300; how long a dead worker's claim is honoured |
| `MAX_SPLIT_AMOUNT_MINOR` | no | default 5,000,000,000 kobo; larger inflows are held, not split |

`PROVIDER_MODE=live` validates its keys at startup and fails fast if one is missing.

---

## Architecture

```
app/
  core/        config, money (integer kobo), security, errors, logging
  db/          engine, session, declarative base
  models/      SQLAlchemy 2.0 models
  schemas/     Pydantic v2 request/response models
  api/v1/      auth, kyc, wallets, collection, beneficiaries, split rules,
               pay cycles, webhooks, internal
  services/    auth, kyc, collection, beneficiaries, split rules, split engine,
               execution, transfers, webhooks, scheduler, notifications, ledger,
               limits, audit
  providers/   PaymentProvider / KycProvider / EmailProvider protocols,
               fakes with fault injection, and the real adapters
alembic/       migrations
tests/         pytest, real PostgreSQL
```

FastAPI + SQLAlchemy 2.0 (sync) + Alembic + PostgreSQL. Sync SQLAlchemy is deliberate:
the target host has 0.1 vCPU, and the async stack buys nothing here while adding
failure modes.

### Money

Integer kobo everywhere: database, domain, API (`*_minor` fields). `Decimal` appears
only to parse a human amount on the way in and to render one on the way out. Paystack
also speaks kobo, so no conversion happens at the provider boundary either.

### The ledger model

Every movement is one `ledger_transactions` row with entries that sum to zero.
Balances are derived as `credits − debits`, and the accounts mean:

| Account | Meaning | Behaviour |
|---|---|---|
| `collection:<user>` | salary held before distribution | rises on inflow, returns to the rule's remainder |
| `wallet:<wallet>` | money the user holds | rises as salary is split in |
| `system:suspense` | the outside world | carries the mirror image of money in and out |

Consequences worth stating: `sum(all balances) == 0` always, and after a 100%
percentage split the collection account is exactly zero. `ledger.assert_book_balanced`
and `execution_service.reconcile` both check this, and tests break it on purpose to
show the checks bite.

### Split calculation

Percentages are basis points (1% = 100 bp), so a share is `gross * bp // 10000` with an
integer remainder. Remainders are handed out one kobo at a time to the largest
fractional parts (largest remainder method), so `sum(shares) == gross` exactly. The
plan asserts its own invariant on construction.

### Duplicate-payment protection

Four independent layers, because one is not enough for money:

1. `pay_cycles` is unique on `(user_id, period_key)`: the same salary period cannot
   be distributed twice, by constraint.
2. `webhook_events.provider_event_id` is unique: a replayed delivery is acknowledged
   and not reprocessed.
3. Transfer references are deterministic (`uuid5(cycle, rule item)`) and unique, so
   every retry is the same transfer at the provider.
4. Ledger postings carry an `idempotency_key` that is unique in the database.

### Retry and uncertain outcomes

- `success` → settled.
- `pending` → committed, awaiting confirmation; the next pass verifies.
- `unknown` (timeout, 5xx) → **committed but unconfirmed**, never resent. The next
  pass verifies under the same reference, and only a provider that clearly has no
  record of it allows a resend.
- `failed` → the commitment is reversed with a second, auditable ledger transaction
  and the transfer is retried until `TRANSFER_MAX_ATTEMPTS`.

### Scheduler

`POST /api/v1/internal/jobs/tick` (header `X-Internal-Secret`) runs one pass:
recover stale claims, execute pending cycles, retry due transfers, flush the outbox.

- A unit of work is claimed by inserting a `jobs` row with a unique `run_key`.
- The cycle is then locked with `FOR UPDATE SKIP LOCKED`.
- A cycle left `executing` by a dead worker is reclaimed after `JOB_STALE_SECONDS`.
- Two ticks in parallel are safe; a test runs them in threads and asserts the cycle
  executes once.

The keep-warm ping is a convenience, not the mechanism. Any caller with the secret can
drive a tick, and a missed tick is caught up by the next one because everything is
selected from database state.

---

## API

Protected routes require `Authorization: Bearer <access_token>`. Errors are
`{"code": "...", "message": "...", "details": {...}}`.

### Auth

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/auth/register` | Create an account (also creates main + savings wallets) |
| POST | `/api/v1/auth/login` | Access + refresh token |
| POST | `/api/v1/auth/refresh` | Rotate refresh token (reuse revokes the family) |
| POST | `/api/v1/auth/logout` | Revoke a refresh token |
| POST | `/api/v1/auth/password-reset/request` | Send a reset link (always 200) |
| POST | `/api/v1/auth/password-reset/confirm` | Set a new password, revoke sessions |
| GET | `/api/v1/auth/me` | Current user |

### KYC

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/kyc/status` | Tier, checks passed, and the limits they unlock |
| POST | `/api/v1/kyc/verifications/bvn` | Verify a BVN with the provider |
| POST | `/api/v1/kyc/verifications/nin` | Verify a NIN with the provider |
| POST | `/api/v1/kyc/verifications/liveness` | Open a liveness session |
| GET | `/api/v1/kyc/verifications` | Attempt history (last four digits only) |

A user is never verified because they said so: only a provider result sets a flag,
whether it arrives as the API answer or as a signature-verified webhook. Full BVNs and
NINs are never stored, only the last four digits and a keyed hash.

### Money and rules

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/v1/wallets` | List / create |
| GET/PATCH | `/api/v1/wallets/{id}` | Retrieve / rename |
| GET | `/api/v1/wallets/{id}/balance` | Live balance from the ledger |
| POST/GET | `/api/v1/collection-account` | Open / read the dedicated salary account |
| GET/POST | `/api/v1/beneficiaries` | List / add (name resolved with the bank first) |
| GET/PATCH/DELETE | `/api/v1/beneficiaries/{id}` | Retrieve / rename / deactivate |
| GET/POST | `/api/v1/split-rules` | List / create |
| GET/PATCH/DELETE | `/api/v1/split-rules/{id}` | Retrieve / update / delete |
| POST | `/api/v1/split-rules/{id}/activate` \| `/deactivate` | Only one active rule per user |
| POST | `/api/v1/split-rules/{id}/preview` | What a given salary would produce |
| GET | `/api/v1/split-rules/targets/available` | Valid destinations |
| GET | `/api/v1/pay-cycles` | Salary periods and their transfers |
| GET | `/api/v1/pay-cycles/{id}` | One period with its transfers |
| GET | `/api/v1/pay-cycles/{id}/reconciliation` | Collection balance vs distributed |
| GET | `/api/v1/transfers` | Payouts with status and attempts |

### Webhooks and internal

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/webhooks/paystack` | `charge.success`, `transfer.success`, `transfer.failed`, `transfer.reversed` |
| POST | `/api/v1/webhooks/dojah` | Liveness results |
| POST | `/api/v1/internal/jobs/tick` | One scheduler pass (shared secret) |
| GET | `/api/v1/internal/jobs/status` | What a tick would pick up |
| GET | `/health` | Liveness |
| GET | `/health/ready` | Readiness: process up and database reachable |

Webhook signatures are checked against the **raw request body** with HMAC-SHA512.
An unsigned or altered body is rejected with 401 and is not stored.

Every error, including input validation, uses one shape:

```json
{"code": "validation_error", "message": "request validation failed",
 "details": {"errors": [{"field": "email", "message": "value is not a valid email address"}]}}
```

Every response carries `X-Request-Id`, and an unexpected error returns that id instead
of a stack trace.

Sensitive routes are rate limited (fixed window, counters in the database so a restart
does not reset them): login per address and per account, registration per address,
password reset per address, and KYC checks per user because each one is a paid provider
call.

### Example

```bash
BASE=http://localhost:8000

curl -s -X POST $BASE/api/v1/auth/register -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"CorrectHorse1","full_name":"Ada Obi"}'

TOKEN=$(curl -s -X POST $BASE/api/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"CorrectHorse1"}' | jq -r .access_token)

# 1. get a collection account the salary can land in
curl -s -X POST $BASE/api/v1/collection-account -H "Authorization: Bearer $TOKEN"

# 2. verify enough to be allowed to disburse
curl -s -X POST $BASE/api/v1/kyc/verifications/bvn -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"bvn":"22222222222"}'

# 3. point the salary somewhere
curl -s -X POST $BASE/api/v1/beneficiaries -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name":"Chidi Okeke","account_number":"0123456789","bank_code":"058","bank_name":"GTBank"}'

curl -s -X POST $BASE/api/v1/split-rules -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name":"Monthly split","mode":"percentage","activate":true,"items":[
        {"target_type":"beneficiary","target_id":"<beneficiary-id>","percentage":"60.00"},
        {"target_type":"wallet","target_id":"<savings-wallet-id>","percentage":"40.00"}]}'

# 4. a salary arrives (Paystack would call this; this is the shape)
curl -s -X POST $BASE/api/v1/webhooks/paystack \
  -H "X-Paystack-Signature: <hmac-sha512 of the body>" -H 'content-type: application/json' \
  -d '{"event":"charge.success","data":{"id":1,"reference":"sal-1","amount":4000000,
       "paid_at":"2026-12-15T09:00:00Z","dedicated_account":{"account_number":"9912345678"}}}'
```

---

## Contributing

`main` is protected: every change arrives as a Pull Request from a task branch and is
merged only after Lead Software Engineer review and CEO approval. The author of a PR does
not merge it, and developers never bypass branch protection. Only the CEO may use the
administrator bypass for an authorized final merge, after both approvals. See
`docs/GIT-WORKFLOW.md`, and complete `.github/pull_request_template.md` for every PR.

---

## Postman and demo

| Artefact | Path |
|---|---|
| Postman collection (43 requests, 11 folders) | `postman/PaySplit.postman_collection.json` |
| Postman environment | `postman/PaySplit.postman_environment.json` |
| Regenerate the collection | `python scripts/build_postman.py` |
| End-to-end demo | `./scripts/demo.sh` (see `docs/DEMO.md`) |

The collection is **generated from the live OpenAPI schema**, so it cannot drift from
the API: every operation appears with the same parameters and a body built from the same
examples the documentation shows. Logging in stores the access token in a collection
variable; creating a wallet, beneficiary, rule or collection account stores its id for
the next request.

The demo script runs the whole product against a local server in `PROVIDER_MODE=fake`,
signing the Paystack and Dojah callbacks itself. It proves the flow works end to end and
proves nothing about the real providers.

---

## Database

`alembic upgrade head` creates 19 tables.

| Table | Purpose |
|---|---|
| `users`, `refresh_tokens`, `password_reset_tokens` | Identity and sessions |
| `kyc_verifications`, `limits_config` | Verification attempts and tier limits |
| `wallets`, `ledger_accounts`, `ledger_transactions`, `ledger_entries` | Money |
| `beneficiaries` | Payout destinations |
| `split_rules`, `split_rule_items` | Distribution rules |
| `collection_accounts`, `pay_cycles`, `transfers` | Salary in, salary out |
| `webhook_events`, `jobs`, `outbox_messages`, `audit_log`, `rate_limit_counters` | Operations |

Migrations: `0001_initial` (schema), `0002_execution` (KYC check type, cycle execution
bookkeeping, transfer reversal link), `0003_rate_limits` (counters). All are additive
and reversible.

---

## Deployment

Target: **Render** (free web service, Docker) + **Neon** (free PostgreSQL).

1. Create a Neon project, copy the **pooled** connection string, append `?sslmode=require`.
2. Render → **New → Blueprint** → this repository. `render.yaml` defines the service,
   health check and variables.
3. Fill the `sync: false` variables. `JWT_SECRET` and `INTERNAL_JOB_SECRET` are generated.
4. Deploy: `scripts/start.sh` runs `alembic upgrade head`, then serves on `$PORT`.
5. Verify `GET /health` and `/docs`.
6. Schedule `POST /api/v1/internal/jobs/tick` every 5–10 minutes from a GitHub Actions
   cron, sending `X-Internal-Secret`.

### Free-tier caveats

Render's free service sleeps after 15 minutes idle and takes about a minute to wake.
Paystack's test webhooks time out after 30 seconds, so the first delivery to a cold
instance is missed and retried hourly (Paystack retries for 10 hours). The scheduler
tick is the same call, so a cron every 5–10 minutes doubles as the keep-warm ping.

---

## Security

- Argon2id password hashing; passwords are never logged or returned.
- 15-minute JWT access tokens; rotating hashed refresh tokens with reuse detection
  that revokes the whole token family.
- Ownership is part of every lookup, so another user's resource is a `404`, not a `403`
  that confirms it exists.
- Webhook signatures verified against raw bytes; unverified events are discarded.
- BVN/NIN never stored or logged: last four digits plus a keyed hash.
- Audit log on registration, login, password reset, KYC outcomes, inflows, blocked
  splits and executions.
- Secrets only from the environment; `.env` is gitignored and `.env.example` documents
  every variable.

---

## Provider integrations

Every external dependency sits behind a protocol in `app/providers/base.py`, so the
application is testable without network access and a provider can be swapped without
touching business logic.

| Provider | Used for | State |
|---|---|---|
| Paystack | Collection accounts, payouts, webhooks | Adapter written, unit-tested; **not verified against the sandbox** |
| Dojah | BVN, NIN, liveness | Adapter written, unit-tested; **not verified against the sandbox** |
| Resend | Transactional email | Adapter written, unit-tested; **not verified against the sandbox** |

Setup steps: `docs/CREDENTIALS-SETUP.md`.

### Known provider limitations

- **Paystack test transfers always succeed.** The sandbox cannot produce a failed
  transfer, so failure, retry and reversal paths are tested against the
  fault-injecting fake (`app/providers/fake.py`) and must be re-verified against live
  behaviour. Every such test is labelled a simulated failure.
- **Paystack amounts are in kobo**, the same unit as the ledger. Sending naira would
  underpay by 100×, so no conversion happens anywhere.
- **Live dedicated virtual accounts** require a registered Nigerian business that has
  completed Paystack go-live. The build targets sandbox parity.
- **Flutterwave** cannot be used for this product: virtual account funding is
  unavailable in its test mode, so the salary-inflow flow cannot be demonstrated.
- **Dojah webhook header name** (`X-Dojah-Signature`) is an assumption; confirm it
  against the dashboard before relying on liveness in production.
