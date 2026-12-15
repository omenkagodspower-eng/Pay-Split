#!/usr/bin/env bash
# End-to-end walkthrough against a running API.
#
# Runs in PROVIDER_MODE=fake: the Paystack and Dojah callbacks are signed here with
# the fake provider's secret, which is what makes the salary arrive without a real
# bank. Nothing in this script touches Paystack or Dojah, and it proves nothing
# about them.
#
#   BASE_URL=http://localhost:8000 ./scripts/demo.sh
#
# Set INTERNAL_JOB_SECRET to include the scheduler tick step.

set -euo pipefail

BASE="${BASE_URL:-http://localhost:8000}"
WEBHOOK_SECRET="${DEMO_WEBHOOK_SECRET:-fake-webhook-secret}"
EMAIL="${DEMO_EMAIL:-ada.obi@example.com}"
PASSWORD="${DEMO_PASSWORD:-CorrectHorse1}"
SALARY_KOBO="${DEMO_SALARY_KOBO:-45000000}"   # ₦450,000.00

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
note() { printf '  %s\n' "$*"; }

json() { python3 -c "import sys,json;d=json.load(sys.stdin);print($1)"; }

sign() {
  # The provider's signature is HMAC-SHA512 over the exact bytes sent.
  printf '%s' "$1" | openssl dgst -sha512 -hmac "$WEBHOOK_SECRET" -hex | sed 's/^.*= //'
}

post_json() {
  local path="$1" body="$2" auth="${3:-}"
  local args=(-sS -X POST "${BASE}${path}" -H 'Content-Type: application/json' -d "$body")
  [ -n "$auth" ] && args+=(-H "Authorization: Bearer ${auth}")
  curl "${args[@]}"
}

get_json() {
  local path="$1" auth="${2:-}"
  local args=(-sS "${BASE}${path}")
  [ -n "$auth" ] && args+=(-H "Authorization: Bearer ${auth}")
  curl "${args[@]}"
}

webhook() {
  local path="$1" body="$2" header="$3"
  local signature
  signature="$(sign "$body")"
  curl -sS -X POST "${BASE}${path}" \
    -H 'Content-Type: application/json' \
    -H "${header}: ${signature}" \
    -d "$body"
}

bold "1. Service health"
get_json /health/ready | python3 -m json.tool

bold "2. Register and log in"
register_body=$(printf '{"email":"%s","password":"%s","full_name":"Ada Obi","phone":"+2348012345678"}' "$EMAIL" "$PASSWORD")
post_json /api/v1/auth/register "$register_body" > /dev/null 2>&1 || note "account already exists, continuing"
TOKEN=$(post_json /api/v1/auth/login "$(printf '{"email":"%s","password":"%s"}' "$EMAIL" "$PASSWORD")" \
  | json "d['access_token']")
note "access token acquired (15 minute lifetime)"
get_json /api/v1/auth/me "$TOKEN" | python3 -m json.tool

bold "3. Wallets"
WALLETS=$(get_json /api/v1/wallets "$TOKEN")
SAVINGS_ID=$(printf '%s' "$WALLETS" | python3 -c "
import sys, json
for wallet in json.load(sys.stdin):
    if wallet['kind'] == 'savings':
        print(wallet['id']); break")
note "savings wallet created automatically at registration: ${SAVINGS_ID}"
post_json /api/v1/wallets '{"label":"Rent","kind":"savings"}' "$TOKEN" | python3 -m json.tool || true

bold "4. Collection account (where the salary lands)"
ACCOUNT=$(post_json /api/v1/collection-account '{}' "$TOKEN")
printf '%s' "$ACCOUNT" | python3 -m json.tool
ACCOUNT_NUMBER=$(printf '%s' "$ACCOUNT" | json "d['account_number']")

bold "5. KYC: BVN, NIN, then liveness"
post_json /api/v1/kyc/verifications/bvn '{"bvn":"22222222222"}' "$TOKEN" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('  BVN  ->',d['status'],'| last4',d['bvn_last4'])"
post_json /api/v1/kyc/verifications/nin '{"nin":"70123456789"}' "$TOKEN" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('  NIN  ->',d['status'],'| last4',d['nin_last4'])"
LIVENESS=$(post_json /api/v1/kyc/verifications/liveness '{}' "$TOKEN")
LIVENESS_REF=$(printf '%s' "$LIVENESS" | json "d['reference']")
note "liveness session opened: ${LIVENESS_REF}"
webhook /api/v1/webhooks/dojah \
  "$(printf '{"event":"kyc.liveness","data":{"reference":"%s","status":"success"}}' "$LIVENESS_REF")" \
  X-Dojah-Signature > /dev/null
note "signed liveness callback accepted"
get_json /api/v1/kyc/status "$TOKEN" | python3 -m json.tool

bold "6. Beneficiary"
BENEFICIARY=$(post_json /api/v1/beneficiaries \
  '{"name":"Chidi Okeke","account_number":"0123456789","bank_code":"058","bank_name":"Guaranty Trust Bank"}' \
  "$TOKEN")
printf '%s' "$BENEFICIARY" | python3 -m json.tool
BENEFICIARY_ID=$(printf '%s' "$BENEFICIARY" | json "d['id']")

bold "7. Split rule: 60% to the beneficiary, 40% to savings"
RULE=$(post_json /api/v1/split-rules "$(printf '{"name":"Monthly salary split","mode":"percentage","activate":true,"items":[{"target_type":"beneficiary","target_id":"%s","percentage":"60.00"},{"target_type":"wallet","target_id":"%s","percentage":"40.00"}]}' "$BENEFICIARY_ID" "$SAVINGS_ID")" "$TOKEN")
printf '%s' "$RULE" | python3 -m json.tool
RULE_ID=$(printf '%s' "$RULE" | json "d['id']")
note "preview of what ₦450,000 would produce:"
post_json "/api/v1/split-rules/${RULE_ID}/preview" '{"gross_amount":"450000.00"}' "$TOKEN" | python3 -m json.tool

bold "8. Salary arrives (signed Paystack charge.success webhook)"
note "amount ${SALARY_KOBO} kobo = $(printf '₦%'"'"'.2f' "$(python3 -c "print(${SALARY_KOBO}/100)")")"
webhook /api/v1/webhooks/paystack "$(printf '{"event":"charge.success","data":{"id":302961,"reference":"demo-salary-dec","amount":%s,"paid_at":"2026-12-15T09:00:00Z","customer":{"email":"%s","customer_code":"CUS_demo"},"dedicated_account":{"account_number":"%s"},"authorization":{"receiver_bank_account_number":"%s"}}}' "$SALARY_KOBO" "$EMAIL" "$ACCOUNT_NUMBER" "$ACCOUNT_NUMBER")" \
  X-Paystack-Signature | python3 -m json.tool

bold "9. The split executed automatically"
CYCLES=$(get_json /api/v1/pay-cycles "$TOKEN")
printf '%s' "$CYCLES" | python3 -m json.tool
CYCLE_ID=$(printf '%s' "$CYCLES" | json "d[0]['id']")
get_json /api/v1/transfers "$TOKEN" | python3 -m json.tool

bold "10. Balances and reconciliation"
note "collection account (should be ₦0.00: everything was allocated):"
get_json /api/v1/collection-account "$TOKEN" | python3 -c "import sys,json;d=json.load(sys.stdin);print('  balance_minor =',d['balance_minor'])"
note "savings wallet (should be 40% = ₦180,000.00):"
get_json "/api/v1/wallets/${SAVINGS_ID}/balance" "$TOKEN" | python3 -m json.tool
get_json "/api/v1/pay-cycles/${CYCLE_ID}/reconciliation" "$TOKEN" | python3 -m json.tool

if [ -n "${INTERNAL_JOB_SECRET:-}" ]; then
  bold "11. Scheduler tick (safe to run at any time)"
  curl -sS -X POST "${BASE}/api/v1/internal/jobs/tick" \
    -H "X-Internal-Secret: ${INTERNAL_JOB_SECRET}" | python3 -m json.tool
fi

bold "12. SIMULATED FAILURE: a payout is returned"
note "Paystack's sandbox cannot fail a transfer, so the failure is injected as a"
note "signed transfer.failed callback. This demonstrates the reversal path only."
REFERENCE=$(get_json /api/v1/transfers "$TOKEN" | json "d[0]['provider_reference']")
webhook /api/v1/webhooks/paystack \
  "$(printf '{"event":"transfer.failed","data":{"id":77120,"reference":"%s","status":"failed"}}' "$REFERENCE")" \
  X-Paystack-Signature | python3 -m json.tool
note "collection account now holds the returned funds again:"
get_json /api/v1/collection-account "$TOKEN" | python3 -c "import sys,json;d=json.load(sys.stdin);print('  balance_minor =',d['balance_minor'])"
note "cycle status reflects the outstanding payout:"
get_json "/api/v1/pay-cycles/${CYCLE_ID}" "$TOKEN" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('  status =',d['status'],'| distributed_minor =',d['distributed_minor'])"

bold "Done"
note "Every figure above comes from the ledger, not from a cached balance."
