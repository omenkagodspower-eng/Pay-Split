# PaySplit API

PaySplit is a **salary distribution platform**. A user's salary lands in a dedicated
collection account; PaySplit distributes it automatically according to rules the user
configures (fixed amounts, percentages, savings), and records every movement in a
balanced double-entry ledger.

This repository is the backend API only. It is built for separate web and mobile
clients; there is no frontend here.

- **Live API:** _not yet deployed — see [Deployment](#deployment)_
- **Docs (Swagger):** `<base-url>/docs`
- **OpenAPI JSON:** `<base-url>/openapi.json`

---

## Status

| Area | State |
|---|---|
| Auth, wallets, beneficiaries, split rules | Implemented and tested |
| Split calculator (fixed + percentage, exact rounding) | Implemented and tested |
| Double-entry ledger and balance invariants | Implemented and tested |
| KYC, collection accounts, split execution, webhooks, scheduler, notifications | **In progress** (hours 16–40 of the build) |
| Provider integrations | Interfaces complete; **fake** adapters in use until sandbox keys are configured. No live integration is claimed as working |

The suite is 67 tests, all passing, 93% statement coverage, run against real PostgreSQL.

---

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

cp .env.example .env
# then set DATABASE_URL and JWT_SECRET in .env:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"

alembic upgrade head
uvicorn app.main:app --reload
```

Open <http://localhost:8000/docs>.

### Tests

```bash
pytest                                     # starts a throwaway PostgreSQL (pgserver wheel)
PAYSPLIT_TEST_DATABASE_URL=postgresql+psycopg://... pytest   # or use an existing database
pytest --cov=app --cov-report=term-missing
ruff check .
```

The suite never touches the network: providers are deterministic fakes.

---

## Configuration

Every value comes from the environment; nothing is hardcoded. See `.env.example`.

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | `postgresql+psycopg://…` (Neon: pooled host, `sslmode=require`) |
| `JWT_SECRET` | yes | ≥ 32 characters; the app refuses to boot without it |
| `APP_ENV` | no | `development` \| `test` \| `production` |
| `PROVIDER_MODE` | no | `fake` (default, no network) or `live` (real sandboxes) |
| `PAYSTACK_SECRET_KEY` | live only | Paystack **test** secret key |
| `PAYSTACK_WEBHOOK_SECRET` | live only | `whsec_…` signing secret |
| `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` | live only | Dojah sandbox keys |
| `RESEND_API_KEY`, `EMAIL_FROM` | live only | Transactional email |
| `INTERNAL_JOB_SECRET` | live only | Shared secret for the scheduler tick |
| `CORS_ORIGINS` | no | Comma-separated list |

`PROVIDER_MODE=live` validates that the keys it needs are present at startup and
fails fast if one is missing.

---

## Architecture

```
app/
  core/        config, money (integer kobo), security (argon2id + JWT), errors, logging
  db/          engine, session, declarative base
  models/      SQLAlchemy 2.0 models
  schemas/     Pydantic v2 request/response models
  api/v1/      auth, wallets, beneficiaries, split rules
  services/    auth, wallets, beneficiaries, split rules, split engine, ledger, limits, audit
  providers/   PaymentProvider / KycProvider / EmailProvider protocols + fakes
alembic/       migrations
tests/         pytest, real PostgreSQL
```

FastAPI + SQLAlchemy 2.0 (sync) + Alembic + PostgreSQL. Sync SQLAlchemy is a
deliberate choice: the target host has 0.1 vCPU, and the async stack buys nothing
for this workload while adding failure modes.

### Money

Money is an **integer number of kobo** in the database, the domain layer and the
API (`*_minor` fields). `Decimal` is used only to parse a human amount on the way
in and to render one on the way out. Floats are never used for money.

### Split calculation

Percentages are stored as **basis points** (1% = 100 bp) so a percentage is always
an exact integer. Allocation uses the largest-remainder method: floor each share,
then distribute the leftover kobo one at a time to the largest fractional parts.
The result is guaranteed to sum to the distributable amount exactly, with no
drift, and the invariant is asserted on every plan (`SplitPlan.check()`).

### Ledger

Every movement of money is one `ledger_transactions` row with two or more
`ledger_entries` whose signed sum is zero. Wallet balances are a **cached
projection** of the entries; the API serves the derived balance, and
`ledger.assert_wallet_balance()` fails loudly if the cache ever diverges.

### Duplicate-payment prevention

- `pay_cycles` is unique on `(user_id, period_key)` — the same salary period
  cannot be executed twice, by constraint rather than by convention.
- Transfer provider references are deterministic (`uuid5` of cycle + rule item)
  and `transfers.provider_reference` is unique, so a retry reuses the reference
  instead of creating a second payment.
- Ledger postings accept an `idempotency_key` that is unique in the database.

---

## API

All protected routes require `Authorization: Bearer <access_token>`.
Errors are `{"code": "...", "message": "...", "details": {...}}`.

### Auth

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/auth/register` | Create an account (also creates main + savings wallets) |
| POST | `/api/v1/auth/login` | Exchange credentials for an access + refresh token |
| POST | `/api/v1/auth/refresh` | Rotate the refresh token (reuse is treated as theft) |
| POST | `/api/v1/auth/logout` | Revoke a refresh token |
| POST | `/api/v1/auth/password-reset/request` | Send a reset link (always 200) |
| POST | `/api/v1/auth/password-reset/confirm` | Set a new password, revoke all sessions |
| GET | `/api/v1/auth/me` | Current user |

### Wallets

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/wallets` | List wallets |
| POST | `/api/v1/wallets` | Create a wallet |
| GET | `/api/v1/wallets/{id}` | Wallet with cached and live ledger balance |
| PATCH | `/api/v1/wallets/{id}` | Rename |
| GET | `/api/v1/wallets/{id}/balance` | Live balance from the ledger |

### Beneficiaries

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/beneficiaries` | List (`?active_only=true`) |
| POST | `/api/v1/beneficiaries` | Add; the account name is resolved with the bank before saving |
| GET | `/api/v1/beneficiaries/{id}` | Retrieve |
| PATCH | `/api/v1/beneficiaries/{id}` | Rename |
| DELETE | `/api/v1/beneficiaries/{id}` | Deactivate (refused if a rule uses it) |

### Split rules

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/split-rules` | List |
| POST | `/api/v1/split-rules` | Create (fixed or percentage) |
| GET | `/api/v1/split-rules/{id}` | Retrieve |
| PATCH | `/api/v1/split-rules/{id}` | Update name, mode, priority, items |
| DELETE | `/api/v1/split-rules/{id}` | Delete (must be inactive) |
| POST | `/api/v1/split-rules/{id}/activate` | Activate (only one active rule per user) |
| POST | `/api/v1/split-rules/{id}/deactivate` | Deactivate |
| POST | `/api/v1/split-rules/{id}/preview` | Show what a given salary would produce, without moving money |
| GET | `/api/v1/split-rules/targets/available` | Beneficiaries and wallets a rule can point at |

### Example

```bash
BASE=http://localhost:8000

curl -s -X POST $BASE/api/v1/auth/register \
  -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"CorrectHorse1","full_name":"Ada Obi"}'

TOKEN=$(curl -s -X POST $BASE/api/v1/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"CorrectHorse1"}' | jq -r .access_token)

curl -s -X POST $BASE/api/v1/beneficiaries -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name":"Chidi Okeke","account_number":"0123456789","bank_code":"058","bank_name":"GTBank"}'

curl -s -X POST $BASE/api/v1/split-rules -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name":"Monthly split","mode":"percentage","activate":true,"items":[
        {"target_type":"beneficiary","target_id":"<beneficiary-id>","percentage":"60.00"},
        {"target_type":"wallet","target_id":"<savings-wallet-id>","percentage":"40.00"}]}'
```

---

## Database

`alembic upgrade head` creates 19 tables. The first migration is `0001_initial`.

| Table | Purpose |
|---|---|
| `users`, `refresh_tokens`, `password_reset_tokens` | Identity and sessions |
| `kyc_verifications`, `limits_config` | Verification records and tier limits |
| `wallets`, `ledger_accounts`, `ledger_transactions`, `ledger_entries` | Money |
| `beneficiaries` | Payout destinations |
| `split_rules`, `split_rule_items` | Distribution rules |
| `collection_accounts`, `pay_cycles`, `transfers` | Salary collection and payouts |
| `webhook_events`, `jobs`, `outbox_messages`, `audit_log` | Operations |

---

## Deployment

Target: **Render** (free web service, Docker) + **Neon** (free PostgreSQL).

1. Create a Neon project, copy the **pooled** connection string, and append
   `?sslmode=require`. This is `DATABASE_URL`.
2. In Render: **New → Blueprint**, point at this repository. `render.yaml` defines
   the service, health check and environment variables.
3. Fill the `sync: false` variables in the Render dashboard. `JWT_SECRET` and
   `INTERNAL_JOB_SECRET` are generated by Render.
4. Deploy. `scripts/start.sh` runs `alembic upgrade head` and then serves on `$PORT`.
5. Verify `GET /health` returns `{"status":"ok"}` and `/docs` renders.

### Free-tier caveat

Render's free web service spins down after 15 minutes without traffic, and the
first request afterwards takes about a minute. Paystack's test-mode webhooks time
out after 30 seconds, so a cold instance will miss the first delivery (Paystack
retries hourly for 10 hours). The scheduler tick below doubles as a keep-warm ping;
a GitHub Actions cron every 10 minutes is enough to keep the service awake during
the assessment window.

---

## Security

- Argon2id password hashing; passwords are never logged or returned.
- Short-lived JWT access tokens (15 min) and rotating, hashed refresh tokens with
  reuse detection that revokes the whole token family.
- Ownership is part of every lookup, so another user's resource is a `404`, not a
  `403` that confirms it exists.
- Audit log on registration, login, password reset and other sensitive operations.
- Secrets only from the environment; `.env` is gitignored and `.env.example`
  documents every variable.

---

## Provider integrations

Every external dependency sits behind a protocol in `app/providers/base.py`, so
the application is testable without network access and a provider can be swapped
without touching business logic.

| Provider | Used for | State |
|---|---|---|
| Paystack | Dedicated collection accounts, payouts, webhooks | Adapter pending sandbox keys |
| Dojah | NIN, BVN, liveness | Adapter pending sandbox keys |
| Resend | Transactional email | Adapter pending sandbox keys |

No integration is claimed as verified until it has been exercised against the
provider's sandbox. See `docs/CREDENTIALS-SETUP.md` for the account setup steps.

### Known provider limitations

- **Paystack test transfers always succeed.** The sandbox cannot produce a failed
  transfer, so failure and retry paths are proven against the fault-injecting fake
  (`app/providers/fake.py`) and must be re-verified against live behaviour.
- **Live dedicated virtual accounts** require a registered Nigerian business that
  has completed Paystack go-live. The build targets sandbox parity.
- **Flutterwave** cannot be used for this product: virtual account funding is
  unavailable in its test mode, so the salary-inflow flow cannot be demonstrated.
