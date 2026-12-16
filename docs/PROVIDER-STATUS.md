# Provider integration status

Four levels, and nothing is claimed at a level it has not reached. The distinction
matters because "the code exists" and "it works against the provider" are different
statements, and only the second one is worth anything before a launch.

| Level | Meaning |
|---|---|
| 1. Implemented adapter | Code exists behind the provider protocol |
| 2. Unit-tested adapter | Tests assert request shape and response mapping against a mock transport |
| 3. Sandbox-connected adapter | A real request has been sent with sandbox keys and answered |
| 4. Successfully verified integration | A full flow, including the callback, has been observed end to end |

## Current position

| Provider | Used for | Level | Evidence |
|---|---|---|---|
| Paystack | Collection accounts, payouts, callbacks | **2** | `tests/test_provider_adapters.py` (mock transport), `tests/test_webhooks.py` (signature and replay against the fake) |
| Dojah | BVN, NIN, liveness | **2** | `tests/test_provider_adapters.py`, `tests/test_kyc.py` |
| Resend | Transactional email | **2** | `tests/test_provider_adapters.py`, `tests/test_scheduler.py` (outbox delivery and failure) |

The Paystack adapter briefly gained an `available_balance()` call (`GET /balance`) to check
whether a late success was still funded. Review rejected the idea and the method was
removed: Paystack reports a merchant-wide balance, not a balance per dedicated account, so
it cannot prove that a specific customer's collection account holds the money. Nothing in
the code now depends on a provider-reported balance.

**No level 3 or 4 claim is made for any provider.** No request has been sent to
Paystack, Dojah or Resend from this repository, because no sandbox key exists here and
creating one requires the owner's identity and business details.

## What level 2 does and does not prove

Proves:

* the request path, method, headers and body shape match the provider's documentation
  (bearer token for Paystack, raw secret in `Authorization` for Dojah, kobo amounts);
* response mapping, including the cases that matter: `pending` and `otp` are not
  success, `5xx` and timeouts are `unknown` not `failed`, and a verification `404` whose
  body names the transfer (`{"status": false, "message": "Transfer not found"}`) means
  the transfer does not exist. Every other rejection (400, 401, 403, 429, a bare `404`)
  is inconclusive and is propagated, never reported as a failed transfer;
* signature verification, including rejecting a re-serialised body and an uppercase
  digest.

Does not prove:

* that the sandbox accepts the payloads, or that field names still match the live API;
* that a real transfer settles, or what Paystack's real failure callbacks look like;
* anything about liveness widget behaviour in Dojah's sandbox.

## What the Paystack sandbox can verify without moving real money

Sandbox transfers are funded by test balance, not customer money, but no key exists in
this repository, so **none of the following has been run**. They are listed so the first
session with a test key has a checklist, and so nothing below is later claimed as done.

Verifiable with a test secret key, no payout required:

* `GET /balance` — the account answers and the key is accepted;
* `GET /bank` and `POST /bank/resolve` — account resolution, no money moves;
* `POST /transferrecipient` — creates a recipient and returns a `recipient_code`;
* `GET /transfer/verify/:reference` — returns `404`-style "not found" for an unknown
  reference, which is the answer the retry path depends on;
* webhook signature: an HMAC-SHA512 of the raw body with the test secret, including the
  re-serialised-body case the adapter already rejects;
* the duplicate-reference rejection: send the same reference twice and capture the exact
  body and status, which is the only way to confirm the message the adapter matches on.

Requires a payout to observe, so it stays untested until the owner authorises a sandbox
transfer:

* a transfer that settles, and the shape of `transfer.success`;
* a transfer that fails, and `transfer.failed`;
* whether a sandbox transfer can be reversed at all, and what `transfer.reversed` carries.

Deliberately not attempted here: any transfer against a live key. Real-money movement is
outside what this round authorises, and a sandbox result would not license it anyway.

## What is needed to reach level 3

1. `PAYSTACK_SECRET_KEY` — test secret key from the Paystack dashboard.
2. `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` — sandbox application credentials.
3. `RESEND_API_KEY`, `EMAIL_FROM` — with a verified sending domain.
4. `PROVIDER_MODE=live`, which makes the app refuse to boot if any of the above is
   missing.

Then: one read against each provider (account resolve, BVN check), one collection
account, one transfer, and one real callback captured at a publicly reachable webhook
URL. Steps are in `docs/CREDENTIALS-SETUP.md`.

## Known provider constraints

| Constraint | Consequence |
|---|---|
| Paystack test transfers always succeed | Failure, retry and reversal paths are tested against the fault-injecting fake (`app/providers/fake.py`) and are labelled as simulated. They must be re-verified at level 3 |
| Paystack amounts are kobo | No conversion anywhere; a naira conversion would underpay by 100× |
| Live dedicated virtual accounts need a registered Nigerian business through Paystack go-live | The build targets sandbox parity; live virtual accounts are a go-live task, not a code task |
| Flutterwave cannot be used | Virtual account funding is unavailable in its test mode, so the salary-inflow flow cannot be demonstrated |
| Dojah webhook header name assumed | The adapter reads `X-Dojah-Signature`. Confirm it in the dashboard; until then a liveness callback may be rejected with 401 |
| Paystack signs with the secret key | There is no `whsec_` value; `PAYSTACK_WEBHOOK_SECRET` exists only for accounts using a separate signing secret |

## How to move a provider to level 4 without guessing

1. Configure the keys on the deployment, not in the repository.
2. Send one request per operation and record the raw response.
3. Trigger a real callback and confirm the event row is `processed` and the ledger
   moved.
4. Only then change the table above, and say which flow was observed.
