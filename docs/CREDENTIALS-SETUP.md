# External account setup

The project owner (CEO) retains ownership of every external account. Nothing below
creates an account with fabricated details, and no credential is ever written to
this repository.

All secrets are stored as **hosting environment variables** (Render dashboard →
Environment) or in a local `.env` file that is gitignored. Never paste a key into a
commit, an issue, a chat message or the README.

---

## 1. Paystack (payments, collection accounts, payouts)

1. Go to <https://dashboard.paystack.com/#/signup> and register with the company
   email. Complete the business profile with **real** company details.
2. Leave the account in **Test Mode** (toggle at the top of the dashboard). No
   go-live approval is needed for sandbox work.
3. Open **Settings → API Keys & Webhooks**. Copy the **Test Secret Key**
   (`sk_test_…`) into `PAYSTACK_SECRET_KEY`.
4. Set the webhook URL to
   `https://<your-service>.onrender.com/api/v1/webhooks/paystack`.
   Paystack signs webhooks with **HMAC-SHA512 of the raw body keyed by your secret
   key**, so `PAYSTACK_SECRET_KEY` alone is enough. `PAYSTACK_WEBHOOK_SECRET` exists
   only for accounts that use a separate signing secret; leave it blank otherwise.
   (There is no `whsec_` value in Paystack, unlike Stripe.)
5. Open **Settings → Transfer approvals** and untick **Confirm transfers before
   sending**. Automated payouts cannot work while transfer OTP is required.
6. Nothing else is needed for sandbox testing: dedicated virtual accounts are
   created with `preferred_bank: "test-bank"`, and Paystack's demo bank app
   simulates a salary transfer into the test account.

Notes
- Live dedicated virtual accounts require a completed go-live review and a
  registered Nigerian business. Do not attempt to switch to live keys during the
  assessment.
- Test transfers always return success, so failures cannot be simulated here.

## 2. Dojah (NIN, BVN, liveness)

1. Go to <https://app.dojah.io/signup> and create an account with the company
   email. Sandbox calls never charge the wallet.
2. Open **Developers → Configuration**. Copy the **App ID** into `DOJAH_APP_ID` and
   the **Secret Key** into `DOJAH_SECRET_KEY`.
3. Base URL stays `https://sandbox.dojah.io`.
4. Subscribe a webhook pointing at
   `https://<your-service>.onrender.com/api/v1/webhooks/dojah`.
   The adapter reads the signature from the `X-Dojah-Signature` header and verifies
   HMAC-SHA512 with the secret key. **Confirm the header name in the dashboard**: if
   Dojah uses a different one, the liveness callback will be rejected with 401 until
   the adapter is updated. This is not verified yet.

Sandbox test values (documented by Dojah):

| Check | Value |
|---|---|
| BVN | `22222222222` |
| NIN | `70123456789` |
| NUBAN / bank code | `3046507407` / `011` |
| OTP | `1234` |

Authentication detail that costs an hour if missed: the secret key is sent **raw**
in the `Authorization` header. Prefixing it with `Bearer` returns `401`.

## 3. Resend (transactional email)

1. Sign up at <https://resend.com>.
2. Create an API key and copy it into `RESEND_API_KEY`.
3. Verify a sending domain (or use the shared test sender for a demo) and set
   `EMAIL_FROM` to a verified address.
4. Free plan: 3,000 emails/month, 100/day — sufficient for the assessment.

## 4. Neon (PostgreSQL)

1. Sign up at <https://neon.tech> and create a project.
2. Copy the **pooled** connection string (host contains `-pooler`).
3. Set it as `DATABASE_URL`, changing the scheme to `postgresql+psycopg://` and
   keeping `?sslmode=require`.
4. Free plan: 0.5 GB storage, 100 compute-hours/month. Migrations run automatically
   on deploy via `scripts/start.sh`.

## 5. Render (hosting)

1. Sign up at <https://render.com> and connect the GitHub account that owns this
   repository.
2. **New → Blueprint**, select this repository. Render reads `render.yaml`.
3. Fill the variables marked `sync: false`: `DATABASE_URL`, the four provider keys,
   `EMAIL_FROM`, `CORS_ORIGINS`.
4. Leave `PROVIDER_MODE=fake` until every key is in place, then set it to `live`.
   The application refuses to boot in `live` mode if a required key is missing.
5. Deploy and confirm `GET /health` returns `{"status":"ok"}`.

## 6. Scheduler and keep-warm

`POST /internal/jobs/tick` requires the `X-Internal-Secret` header equal to
`INTERNAL_JOB_SECRET`. A GitHub Actions scheduled workflow calling it every 5–10
minutes both runs due pay cycles and keeps the free instance awake.

The tick is not the only way work happens: any caller holding the secret can drive
one, and a missed tick is caught up by the next because everything is selected from
database state. Keep-warm is a convenience, not the guarantee.

---

## Rotating a credential

1. Revoke or regenerate the key in the provider dashboard.
2. Update the variable in Render (the service restarts automatically).
3. Update `.env` locally if you keep one.
4. Never reuse a key that has appeared in a screenshot, a document or a chat.
