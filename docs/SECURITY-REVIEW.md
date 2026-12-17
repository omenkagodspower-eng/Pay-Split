# Security review

Reviewed: authentication, authorization, KYC enforcement, sensitive-data exposure,
password and token handling, webhook verification, duplicate events, rate limiting,
environment variables, error responses, audit logging, log content.

## Findings and fixes

### S1. No rate limiting (fixed)

Login, registration, password reset and KYC lookups were unthrottled. KYC matters
because each attempt is a paid Dojah call; login matters because there was no cost to
guessing.

**Now:** a fixed-window limiter backed by the `rate_limit_counters` table.

| Route | Key | Default |
|---|---|---|
| `POST /auth/login` | caller address | 10 per 15 min |
| `POST /auth/login` | normalised email | 5 per 15 min |
| `POST /auth/register` | caller address | 10 per 15 min |
| `POST /auth/password-reset/request` | caller address | 5 per 15 min |
| `POST /kyc/verifications/*` | authenticated user | 20 per 15 min |

Counters live in the database so a restart or a second worker does not reset an
attacker's budget. The increment is one atomic upsert, so concurrent requests cannot
read the same count. The account-level limit applies even when the password is correct,
so an attacker cannot distinguish a hit from a miss by watching the status change.

### S2. Rate-limit counters rolled back on failure (fixed)

The first implementation shared the request transaction, so a rejected login rolled
back its own counter: the exact attempt worth counting never consumed budget and the
throttle never fired. The count is now committed in its own short transaction.
`test_login_is_throttled_per_account` fails if this regresses.

### S3. Two different error shapes (fixed)

FastAPI returned `{"detail": [...]}` for input errors and `{"code", "message"}` for
domain errors, forcing clients to special-case 422. A `RequestValidationError` handler
now converts everything to one shape, and every operation documents the same error
responses.

### S4. Unhandled exceptions returned a bare 500 (fixed)

A crash produced Starlette's plain-text response with no way to correlate it to a log.
There is now a JSON handler returning `{"code": "internal_error", "message": ...,
"request_id": ...}`, and every response carries `X-Request-Id`. The exception detail
stays in the server log, which is redacted.
`test_an_unhandled_error_leaks_nothing` asserts no DSN, password or traceback reaches
the client.

### S5. Log redaction matched exact key names only (fixed)

`paystack_secret_key` and `X-Paystack-Signature` were not redacted, because the list
held `secret_key` and `authorization`. Redaction now matches key fragments and also
scrubs credentials inside free-text messages (`Bearer …`, `sk_live_…`, `re_…`).
Tests: `test_logs_redact_secrets_by_key_fragment`,
`test_logs_redact_identity_and_payment_data`,
`test_logs_scrub_credentials_inside_free_text`.

### S6. Health check did not prove the database worked (fixed)

`/health` reported the process was alive even with a dead database, so Render would not
restart a broken instance. `/health/ready` performs a `SELECT 1`; the blueprint now
health-checks that path.

## Authorization boundary: running work versus deciding money moved

`X-Internal-Secret` authenticates the scheduler. That is a service credential: it may
trigger due work and retry a payout under the same reference, but it may not decide that a
parked payout is booked. That decision has a person's name on it. Sharing one secret
between the two would let the cron job, or anything that can read the cron secret, book a
payout and sign it with somebody's name.

| Route | Authority | What it may do |
|---|---|---|
| `POST /internal/jobs/tick` | `X-Internal-Secret` | Run due work, retry under the same reference |
| `GET /internal/reconciliations` | operator bearer token | Read open cases and their evidence |
| `POST /internal/reconciliations/{id}` | operator bearer token | Book or leave a parked payout |

* The operator name is resolved from the token, so a request cannot attribute a decision
  to somebody else. `RECONCILIATION_OPERATORS` holds one token per person; each is
  revocable alone.
* Tokens are compared in constant time against every configured token, including after a
  match, so timing does not reveal which token was close.
* With no operators configured, both endpoints refuse everything. Live mode also refuses
  to boot without at least one.
* The audit trail records the authenticated name. A test asserts a second operator's
  decision is attributed to the second operator even when the request claims otherwise,
  and another asserts the scheduler secret is refused here.

## Verified as already correct

| Area | Control |
|---|---|
| Passwords | Argon2id hashing; never logged, returned or included in errors |
| Access tokens | 15-minute JWT, HS256, subject re-checked against the database on every request |
| Refresh tokens | Hashed at rest, rotated on use, reuse revokes the whole token family |
| Authorization | Ownership is part of every lookup; another user's resource returns 404, not 403, so existence is not confirmed |
| KYC enforcement | Tier is derived from provider results only; limits are checked in the engine before the first ledger posting |
| Webhook signatures | HMAC-SHA512 over the raw bytes; an unsigned or altered body is rejected with 401 and is not stored |
| Duplicate events | Unique provider event id; a replay is acknowledged and not reprocessed |
| Identity data | BVN/NIN never stored: last four digits plus a keyed hash. KYC responses contain no full identifier |
| Secrets | Environment only; `.env` gitignored; `.env.example` documents every variable; `PROVIDER_MODE=live` refuses to boot with a key missing |
| Audit log | Registration, login, password reset, KYC outcomes, inflows, blocked splits, executions and reversal conflicts |
| CI | No secret is echoed; the scheduler workflow builds its header from the environment and logs only the response |

## Residual risks

1. **Rate limiting is per address, and `X-Forwarded-For` is trusted.** Behind Render the
   header is set by the proxy, which is correct there; a deployment without a trusted
   proxy would let a client spoof it. The login email limiter is the backstop.
2. **No request-body size limit.** A very large body is parsed before any handler runs.
3. **No webhook IP allowlist.** The signature is the control; an allowlist would be
   defence in depth.
4. **No audit-log retention policy or tamper protection.** Rows are append-only by
   convention, not by database permission.
5. **No MFA for users.** Not in the agreed scope.
6. **Tokens are stateless JWTs.** Revocation covers refresh tokens; an access token
   remains valid for its 15 minutes after logout. That window is the deliberate cost of
   not querying a session store on every request.
7. **Account numbers are returned in full** to their owner for beneficiary display. This
   is the owner's own data, but a client that logs responses would leak it, which is why
   the server-side logs redact it.
