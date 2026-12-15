# PaySplit Backend — Implementation Plan
**Checkpoint:** Hours 0–4 (inspection, provider validation, architecture)
**Prepared:** 2026-12-15 11:42 UTC · **Deadline:** 2026-12-17 11:42 UTC
**Repo:** https://github.com/omenkagodspower-eng/Pay-Split

---

## 1. Repository inspection (re-verified at 11:42 UTC)

| Item | Finding |
|---|---|
| Repo exists | Yes, public, `main`, MIT licence |
| Files | `.gitignore` (4,698 B, Python template), `LICENSE` (1,076 B), `README.md` (11 B, content: `# Pay-Split`) |
| Commits | 1 — "Initial commit", 2026-12-15T11:26:02Z, GitHub web flow |
| Branches / tags / releases | `main` only, unprotected. No tags, no releases |
| Issues / PRs | 0 / 0 |
| Actions | No workflows, 0 runs |
| Languages | None detected (0 KB) |
| Local dev environment | Python 3.11.18, git, pip OK. PostgreSQL 16.2 available locally via the `pgserver` wheel, so the full test suite can run against real Postgres, not SQLite |

**Conclusion:** greenfield. Nothing to preserve, nothing to break. No edits have been made.

---

## 2. Missing inputs (reported, not invented)

These are materially required and were **not** supplied:

1. **The "Talent Nation Backend Engineer Role Brief" and "PaySplit Brief Description"** were referenced as "supplied" but are not attached to this conversation and are not in the repo. Everything below is derived from the requirements in the assignment message itself.
2. **Verification-tier transaction limits.** The brief mandates "applicable verification-based transaction limits" without stating values. Assumption: configurable defaults (unverified: no disbursement; BVN-only: ₦50,000/day; BVN + NIN + liveness: ₦5,000,000/day) held in a config table, adjustable without code change. **Needs confirmation.**
3. **Credentials.** The brief says "any credentials previously exposed in the brief must be rotated before use". None were supplied, so there is nothing to rotate. No secret will ever be committed; `.env` is gitignored and `.env.example` documents every variable.
4. **Sandbox API keys** for Paystack and Dojah must be created under the owner's identity (email + business details). I cannot self-provision these.

---

## 3. Provider capability validation (documentation-verified, not yet tested)

Nothing below is claimed as working. Each is a documented capability that must be proven against the live sandbox in Hours 16–30.

### 3.1 Payment / collection accounts

| Provider | Dedicated collection account in **sandbox** | Transfer payouts in sandbox | Verdict |
|---|---|---|---|
| **Paystack** | Yes. `POST /dedicated_account` with `preferred_bank: "test-bank"` under a test secret key. `charge.success` fires with `channel: "dedicated_nuban"`. Paystack's demo bank app simulates the salary landing in the account | Yes. `POST /transfer` with a `nuban` recipient; Nigerian merchants may use a regular bank account as a test recipient (test transfer account: Zenith `1000000001`, code `057`) | **Selected** |
| Monnify | Yes, reserved accounts + payment simulator | Yes, disbursement API | Viable fallback |
| Flutterwave | **No.** "Virtual account funding" is explicitly unavailable in test mode | Yes | Rejected: cannot demonstrate the core collection flow |

**Material Paystack limitations found (reported now, not at deadline):**
- *"Test transfers always return success, because there is no processing involved."* The sandbox cannot natively produce a failed transfer, so `transfer.failed` / retry paths cannot be exercised against the real sandbox. **Mitigation:** a `TransferProvider` interface with a fault-injection implementation used in tests, plus documented manual verification. This is a test-fidelity limit, not a design gap.
- Live DVAs require a registered Nigerian business that has completed Paystack go-live. Test mode does not. Delivery is therefore a **sandbox-proven** integration; go-live is out of scope for 48h.
- Test-mode webhooks retry hourly for 10 hours with a 30 s timeout (live: 4 tries every 3 min, then hourly for 72 h). A cold-starting free host taking ~60 s will miss the first attempt, so keep-warm is mandatory (see §9).
- Transfer OTP must be disabled in the dashboard for automated payouts.

**Webhook verification (verified):** `Paystack-Signature: t=<unix>,v1=<kid>:<hex>` where the hex is HMAC-SHA512 over `t + "." + raw_body`, 300 s tolerance, multiple `v1` values during secret rotation, constant-time compare. Legacy `x-paystack-signature` = HMAC-SHA512 of raw body while a secret key exists. Raw bytes must be read before JSON parsing.

**Beneficiary validation (verified):** `GET /bank` for bank codes, `GET /bank/resolve?account_number=&bank_code=` to confirm the account name before any transfer.

### 3.2 KYC / identity verification

| Provider | Free sandbox for NIN/BVN | Liveness | Verdict |
|---|---|---|---|
| **Dojah** | Yes. `sandbox.dojah.io`, mock data, "never charges your wallet", deterministic test values (NIN `70123456789`, BVN `22222222222`, NUBAN `3046507407`/bank `011`, OTP `1234`) | Yes: Face Auth + EasyOnboard hosted flow capturing selfie/liveness, results delivered by webhook | **Selected** |
| Smile ID | No for a 48 h build: NIN and BVN require completed KYC **and a funded wallet**, in sandbox as well as production | Yes | Rejected on time-to-access |
| Prembly | Yes (`test_sk_` keys, free sample data) | Yes | Viable fallback |

**Dojah auth (verified):** `Authorization: <secret_key>` sent raw (a `Bearer` prefix returns 401) plus `AppId: <app_id>`. Webhooks subscribe via `POST /api/v1/webhook/subscribe` and are signed with HMAC-SHA256. A hosted `kyc_widget` flow returns `reference_id` + `verification_status` + per-step data including the selfie.

### 3.3 Email

**Resend** free plan: 3,000 emails/month, 100/day, 3 domains. HTTP API, no SMTP to configure. Selected.

### 3.4 Free hosting (candidates)

| Platform | Free limits | Sleep behaviour | Verdict |
|---|---|---|---|
| **Render** web service | 512 MB / 0.1 CPU, free Postgres expires after 30 days | Spins down after 15 min idle, ~60 s cold start | **Selected** with keep-warm |
| Koyeb | 1 free instance: 512 MB / 0.1 vCPU / 2 GB SSD, no worker services, no volumes | Scales to zero after 1 h idle | Fallback (weaker CPU, slower wake path) |
| Fly.io / Railway | Trial credit only, card required | n/a | Rejected: not free |
| Vercel | Hobby cron limited to once/day, 10–60 s function limits | n/a | Rejected: scheduling and long webhook work do not fit |

**Database:** Neon free Postgres (0.5 GB storage, 100 CU-hours/month, always available, pooled connection string). Render's free Postgres is avoided because it is deleted after 30 days.

---

## 4. Architecture

Single deployable FastAPI service, layered so the money logic is testable without HTTP or providers:

```
app/
  main.py                 app factory, routers, exception handlers, /health
  core/
    config.py             pydantic-settings, fail-fast on missing env
    security.py           argon2id hashing, JWT issue/verify, token rotation
    money.py              Money type = int minor units (kobo); Decimal only at parse/format
    errors.py             domain error hierarchy -> HTTP mapping
    logging.py            structured JSON logs, secret redaction
  db/
    session.py            engine, session dependency, transaction scope
    base.py               declarative base, naming conventions
  models/                 SQLAlchemy 2.0 models (see §5)
  schemas/                Pydantic v2 request/response models
  api/v1/
    auth.py  users.py  kyc.py  wallets.py  beneficiaries.py
    split_rules.py  pay_cycles.py  transactions.py  webhooks.py  admin_jobs.py
  services/
    auth_service.py  kyc_service.py  wallet_service.py
    beneficiary_service.py  split_rule_service.py
    split_engine.py       pure calculation, no I/O
    ledger.py             double-entry postings, invariants
    transfer_service.py   idempotent payout orchestration + retries
    collection_service.py DVA provisioning
    reconciliation_service.py
    notification_service.py
  providers/
    base.py               PaymentProvider / KycProvider / EmailProvider protocols
    paystack.py  dojah.py  resend.py
    fake.py               deterministic fakes + fault injection
  jobs/
    runner.py             tick loop, claim-and-execute with SKIP LOCKED
    tasks.py              cycle_due, retry_transfers, reconcile, outbox_flush
  templates/emails/
alembic/                  migrations
tests/                    pytest, real Postgres
Dockerfile  render.yaml  .github/workflows/ci.yml
```

**Framework:** FastAPI + SQLAlchemy 2.0 (sync) + Alembic + Pydantic v2. Sync SQLAlchemy is chosen deliberately over async: fewer failure modes under a 0.1 vCPU free instance, and FastAPI runs sync endpoints in a threadpool. Postgres only; SQLite is not used because `FOR UPDATE SKIP LOCKED` and strict numeric semantics are load-bearing.

---

## 5. Data model

| Table | Purpose / key constraints |
|---|---|
| `users` | email (unique, citext), password_hash, status, kyc_tier, created_at |
| `refresh_tokens` | hashed token, user, expires_at, revoked_at, rotated_from |
| `password_reset_tokens` | single-use, hashed, expiry, used_at |
| `kyc_verifications` | user, provider, reference_id (unique), checks (bvn/nin/liveness), status, raw_payload, verified_at |
| `wallets` | user, kind (`main`/`savings`), currency, **cached** balance_minor, version |
| `collection_accounts` | user (unique), provider, dva account_number, bank, account_name, active, assignment_status |
| `beneficiaries` | user, bank_code, account_number, resolved_account_name, status, unique(user, bank_code, account_number) |
| `split_rules` | user, name, mode (`fixed`/`percentage`), priority, active, effective_from |
| `split_rule_items` | rule, target_type (`beneficiary`/`savings_wallet`/`self`), target_id, fixed_amount_minor, percentage_bp (basis points), unique(rule, target) |
| `pay_cycles` | user, period_key (`YYYY-MM`), status, gross_in_minor, unique(user, period_key) ← **duplicate-cycle guard** |
| `ledger_transactions` | id, kind, reference (unique), status, occurred_at, source, idempotency_key (unique where not null) |
| `ledger_accounts` | chart of accounts: `collection:<user>`, `wallet:<id>`, `suspense`, `fees` |
| `ledger_entries` | transaction, account, direction, amount_minor; **invariant: per transaction, sum(debits) == sum(credits)** |
| `transfers` | transaction, beneficiary, amount_minor, provider_reference (**unique**, deterministic), status, attempts, next_attempt_at, last_error |
| `webhook_events` | provider, provider_event_id (**unique**), signature_verified, received_at, processed_at, payload |
| `outbox_messages` | notification queue: type, recipient, payload, sent_at, attempts |
| `jobs` | name, run_key (**unique** — single-flight), locked_at, locked_by, attempts, status |
| `audit_log` | actor, action, entity, entity_id, before/after, ip, created_at |
| `limits_config` | kyc_tier, daily_disbursement_limit_minor, per_transaction_limit_minor |

Every monetary column is `BIGINT` minor units with a `CHECK (amount_minor > 0)` on entries and `>= 0` on balances.

---

## 6. Money and ledger correctness

- **Representation:** integer kobo end to end. `Decimal` appears only when parsing user input and formatting responses. No floats anywhere; a lint test greps for `float(` in `app/`.
- **Double entry:** every movement is one `ledger_transaction` with ≥2 `ledger_entries` whose signed sum is zero, enforced in the service layer and re-asserted by a DB-level test. Wallets hold cached balances that must equal the ledger sum; a `reconcile` job verifies this for every wallet and fails loudly on drift.
- **Salary inflow:** credit `collection:<user>`, debit `suspense`. Split execution then debits `collection:<user>` into `wallet:<savings>` and to each beneficiary payout. A payout only leaves the collection account once the provider accepts it, and the transfer row is the record of that debit.
- **Rounding:** percentages are stored as basis points (integer, `1% = 100 bp`). Allocation uses the **largest-remainder method**: floor each share, distribute the leftover kobo one at a time by descending fractional remainder (ties by rule-item id). Result is guaranteed to sum exactly to the distributable amount, with zero drift. Fixed amounts are validated to sum to ≤ gross.
- **Validation:** percentage items must total exactly 10,000 bp when the rule is `percentage` mode; duplicate targets rejected; a rule cannot be activated with no items; changing rules mid-cycle is refused while a cycle is `executing`.
- **Idempotency:** client `Idempotency-Key` header on mutating endpoints, stored with the response hash and replayed. Provider transfer `reference` is deterministic: `uuid5(namespace, f"{cycle_id}:{rule_item_id}")`, 16–50 chars, matching Paystack's constraints, so a retry of the same logical transfer can never double-pay. `transfers.provider_reference` is UNIQUE.
- **Webhooks:** raw body read before parsing, signature verified, `webhook_events.provider_event_id` UNIQUE so redelivery is a no-op, `200` returned immediately and processing handed to the job table. State only ever moves forward (`pending → success|failed`), and an unknown event id is stored and acknowledged rather than erroring.
- **Never assume success:** a transfer is `pending` until `transfer.success` or a verify call says otherwise. Status transitions are guarded so a `failed` transfer cannot be flipped to `success` by a late duplicate.

---

## 7. Split engine and scheduling

1. `charge.success` for a `dedicated_nuban` → record inflow against `collection_accounts` → open/attach `pay_cycles` row keyed `(user, YYYY-MM)` → enqueue `cycle_due`.
2. `cycle_due` claims the cycle with `SELECT ... FOR UPDATE SKIP LOCKED`, moves status `pending → executing`, snapshots the active rules (so later edits cannot change an in-flight cycle), computes the plan with the pure calculator, posts the ledger entries, then creates `transfers` rows.
3. Each transfer is executed by `retry_transfers` with capped exponential backoff (1m, 5m, 15m, 1h, 6h; max 6 attempts) and the same deterministic reference.
4. Manual trigger: `POST /pay-cycles/{id}/execute`, allowed only when the cycle is `pending` and the user's KYC tier permits disbursement.
5. Single-flight jobs use a `jobs.run_key` UNIQUE constraint plus `SKIP LOCKED` claiming, so two cron invocations can never run the same cycle twice.
6. Scheduler: a `POST /internal/jobs/tick` endpoint protected by a shared secret, called by a GitHub Actions cron every 10 minutes. This doubles as the Render keep-warm ping. An in-process APScheduler runs the same tick in local development only, so behaviour is identical without a second code path.

---

## 8. Security

Argon2id password hashing · short-lived JWT access tokens (15 min) + rotating hashed refresh tokens with reuse detection · `require_user` / `require_kyc_tier` dependencies on every protected route · Pydantic v2 validation with strict money types · per-IP and per-account rate limits on auth endpoints, stored in Postgres (no Redis) · security headers and CORS allowlist · structured audit log on login, KYC submission, rule changes, manual trigger, transfer execution · secrets only via env vars, `.env.example` documents each, `config.py` fails fast at boot if one is missing · generic error bodies with correlation ids, no stack traces in responses · Paystack signature verification plus optional IP allowlist (52.31.139.75, 52.49.173.169, 52.214.14.220) · Dojah HMAC-SHA256 webhook verification.

---

## 9. Deployment

- **Render** free web service via `render.yaml` + Dockerfile, `GET /health` for health checks.
- **Neon** free Postgres, pooled connection string, `alembic upgrade head` on release.
- **Keep-warm + scheduler:** GitHub Actions cron every 10 minutes → `POST /internal/jobs/tick` (secret header). This is the same call that runs due pay cycles, so warmth and scheduling share one mechanism.
- **Secrets** set in the Render dashboard, never in the repo.
- **Verified live URL** with `/health`, `/docs` (Swagger), and a signed webhook round-trip from Paystack's dashboard ping.
- Risk accepted and disclosed: free-tier cold starts. If wake latency proves disruptive to webhook delivery, the fallback is Koyeb (1 h idle window) at the cost of CPU.

---

## 10. Test plan (pytest, real Postgres via `pgserver` locally / service container in CI)

| Module | Covers |
|---|---|
| `test_auth.py` | register, duplicate email, login, bad password, refresh rotation + reuse detection, logout, password reset flow, token expiry |
| `test_authorization.py` | cross-user access to wallets/beneficiaries/rules returns 403/404, unauthenticated 401 |
| `test_kyc.py` | verification states, unverified user blocked from disbursement, tier limits enforced, provider failure handled |
| `test_wallets.py` | create, list, update, balance reflects ledger only |
| `test_beneficiaries.py` | resolve validation, invalid account rejected, duplicate rejected, deactivate |
| `test_split_calculator.py` | fixed, percentage, mixed, rounding to the kobo, 100% validation, insufficient funds, conflicting configs |
| `test_ledger.py` | every transaction balances, wallet cache equals ledger sum, reconciliation detects drift |
| `test_split_execution.py` | end-to-end cycle, duplicate cycle refused, idempotent re-run, concurrent execution single-flights |
| `test_transfers.py` | success, injected failure, retry backoff, max attempts, deterministic reference prevents double pay |
| `test_webhooks.py` | valid signature accepted, invalid rejected, replay ignored, out-of-order events, unknown event stored |
| `test_scheduling.py` | due cycle picked up once, not twice; not-yet-due skipped |
| `test_notifications.py` | split completed, transfer failed, KYC result emails queued and rendered |
| `test_idempotency.py` | repeated `Idempotency-Key` returns the same response, no duplicate side effects |

Target: ≥90% coverage on `services/`, with `split_engine.py` and `ledger.py` at 100%. CI runs lint (ruff), type check (mypy), migrations, and the full suite on every push; results published in the README badge.

---

## 11. Schedule (UTC, 48 h from 2026-12-15 11:42)

| Window | Work | Checkpoint report |
|---|---|---|
| H0–4 · 11:42–15:42 Dec 15 | Inspection, provider validation, architecture | **This plan** |
| H4–16 · 15:42 Dec 15 – 03:42 Dec 16 | Scaffold, config, DB models, migrations, auth, wallets, beneficiaries, split-rule CRUD, first tests | Foundation report |
| H16–30 · 03:42–17:42 Dec 16 | Paystack adapter, DVA provisioning, webhooks, split engine, ledger, transfers, idempotency, retries, scheduler | Engine report |
| H30–40 · 17:42 Dec 16 – 03:42 Dec 17 | Dojah KYC + liveness, notifications, security review, end-to-end, bug fixes | Testing/security report |
| H40–48 · 03:42–11:42 Dec 17 | Deploy, verify live endpoints, Swagger, Postman collection, README, tool-choice doc, demo script | Final delivery |

**Deadline: 2026-12-17 11:42 UTC.**

---

## 12. Decisions requiring approval

1. **Paystack** as the payment provider (verified sandbox DVAs; Flutterwave rejected because virtual account funding is unavailable in test mode).
2. **Dojah** as the KYC provider (free sandbox for NIN/BVN + liveness; Smile ID needs a funded wallet before NIN/BVN work at all).
3. **Render + Neon** as the free deployment target, accepting free-tier cold starts mitigated by keep-warm.
4. **Verification-tier limits** — confirm or replace the proposed defaults in §2.2.
5. **Supply the two referenced briefs** if they contain requirements beyond the assignment message.
6. **Provide sandbox keys** (`PAYSTACK_SECRET_KEY`, `PAYSTACK_WEBHOOK_SECRET`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`, `RESEND_API_KEY`) and authorize creation of the Render/Neon accounts, or create them and hand over the keys.

Items 1–3 are reversible and I will proceed on them unless redirected. Items 4–6 block the payment and KYC integration and the deployed deliverable.


---

## Delivery status (updated after Hours 16–30)

| Phase | Hours | State |
|---|---|---|
| Validation and architecture | 0–4 | Done |
| Foundation: structure, DB, models, auth, wallets, beneficiaries, rules, ledger | 4–16 | Done, 67 tests |
| KYC, Paystack adapter, split execution, duplicate protection, scheduler | 16–30 | Done, 144 tests |
| Hardening, deployment, Postman collection, demo | 30–40 | Next |
| Buffer and final report | 40–48 | Planned |

Delivered in Hours 16–30: KYC (BVN/NIN/liveness, tier enforcement, attempt history,
signed webhooks), collection accounts, salary recognition, the full split execution
engine, transfer retries with verification-before-resend, reversal of failed payouts,
webhook signature verification with raw-body HMAC, event deduplication, a
database-backed scheduler with single-flight claims and stale-claim recovery, the
transactional outbox, and the three provider adapters.

Open items: sandbox keys (Paystack, Dojah, Resend), Render and Neon accounts, and the
two referenced briefs. No integration is claimed as verified until a real sandbox call
is observed.
