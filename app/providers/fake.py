"""Deterministic in-process providers.

These are not mocks bolted onto tests: they implement the same protocols the real
adapters do, so the services under test exercise the real code paths.

The payment fake can be told how to answer the next calls, which is how the
failure, retry and uncertain-outcome paths are tested. That is a documented
limitation of Paystack's sandbox: its test transfers always succeed, so a failed
or timed-out transfer cannot be produced there. Every failure test in this
repository is therefore a *simulated* provider failure, and says so.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import threading

from app.providers.base import (
    CollectionAccountResult,
    IdentityCheckResult,
    ProviderUnavailable,
    Recipient,
    ResolvedAccount,
    TransferOutcome,
    TransferResult,
)

# Documented sandbox test identifiers (Dojah).
FAKE_BVN = "22222222222"
FAKE_NIN = "70123456789"

# Signing secret used by the fakes. Never a real credential.
FAKE_WEBHOOK_SECRET = b"fake-webhook-secret"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def fake_signature(raw_body: bytes) -> str:
    """Produce a valid signature for the fakes, as the provider would."""
    return hmac.new(FAKE_WEBHOOK_SECRET, raw_body, hashlib.sha512).hexdigest()


class FakePaymentProvider:
    name = "fake-paystack"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counter = itertools.count(1)
        # Fault injection: how the next N calls should answer.
        self.fail_next = 0
        self.unknown_next = 0
        self.pending_next = 0
        self.raise_next = 0
        self.transfers: dict[str, TransferResult] = {}
        self.recipients: dict[str, Recipient] = {}
        self.initiate_calls: list[dict] = []
        self.verify_calls: list[str] = []
        self.collection_calls: list[dict] = []
        self.balance_calls = 0
        # What the provider reports it holds, in minor units. Set to ``None`` to
        # model a balance that cannot be established, or ``raise_balance`` to
        # model the balance endpoint being unavailable. This is a configured
        # observation, not a simulated cash ledger: the fake does not move money.
        self.balance_minor: int | None = 100_000_000
        self.raise_balance = 0

    def resolve_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        if len(account_number) < 6:
            raise ValueError("account number is too short")
        if account_number.endswith("0000"):
            raise ValueError("account number could not be resolved")
        return ResolvedAccount(
            account_number=account_number,
            account_name=f"TEST ACCOUNT {account_number[-4:]}",
            bank_code=bank_code,
        )

    def create_transfer_recipient(
        self, *, name: str, account_number: str, bank_code: str
    ) -> Recipient:
        code = f"RCP_{_digest(account_number + bank_code)[:14]}"
        recipient = Recipient(
            recipient_code=code, account_number=account_number, bank_code=bank_code
        )
        self.recipients[code] = recipient
        return recipient

    def initiate_transfer(
        self,
        *,
        recipient_code: str,
        amount_minor: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        with self._lock:
            self.initiate_calls.append(
                {
                    "recipient_code": recipient_code,
                    "amount_minor": amount_minor,
                    "reference": reference,
                    "reason": reason,
                }
            )
            # A repeated reference returns the first answer, exactly like a real
            # provider: this is what makes a retry safe.
            if reference in self.transfers:
                return self.transfers[reference]
            if self.raise_next > 0:
                self.raise_next -= 1
                raise TimeoutError("simulated provider timeout")
            if self.unknown_next > 0:
                self.unknown_next -= 1
                result = TransferResult(
                    outcome=TransferOutcome.UNKNOWN,
                    provider_reference=reference,
                    message="simulated uncertain response",
                )
            elif self.pending_next > 0:
                self.pending_next -= 1
                result = TransferResult(
                    outcome=TransferOutcome.PENDING,
                    provider_reference=reference,
                    provider_transfer_code=f"TRF_{next(self._counter):08d}",
                    message="simulated pending transfer",
                )
            elif self.fail_next > 0:
                self.fail_next -= 1
                result = TransferResult(
                    outcome=TransferOutcome.FAILED,
                    provider_reference=reference,
                    message="simulated provider failure",
                )
            else:
                result = TransferResult(
                    outcome=TransferOutcome.SUCCESS,
                    provider_reference=reference,
                    provider_transfer_code=f"TRF_{next(self._counter):08d}",
                    message="simulated success",
                )
            self.transfers[reference] = result
            return result

    def settle(self, reference: str, outcome: TransferOutcome) -> None:
        """Move a pending transfer to its final state, as a webhook would."""
        self.transfers[reference] = TransferResult(
            outcome=outcome,
            provider_reference=reference,
            provider_transfer_code=f"TRF_{_digest(reference)[:8]}",
            message=f"simulated {outcome.value}",
        )

    def verify_transfer(self, reference: str) -> TransferResult:
        with self._lock:
            self.verify_calls.append(reference)
            if self.raise_next > 0:
                self.raise_next -= 1
                raise TimeoutError("simulated provider timeout")
            return self.transfers.get(
                reference,
                TransferResult(
                    outcome=TransferOutcome.PENDING, provider_reference=reference
                ),
            )

    def available_balance(self) -> int | None:
        self.balance_calls += 1
        if self.raise_balance > 0:
            self.raise_balance -= 1
            raise ProviderUnavailable("simulated balance endpoint outage")
        return self.balance_minor

    def create_collection_account(
        self, *, email: str, full_name: str, phone: str | None
    ) -> CollectionAccountResult:
        self.collection_calls.append(
            {"email": email, "full_name": full_name, "phone": phone}
        )
        suffix = int(_digest(email)[:6], 16) % 10000
        return CollectionAccountResult(
            account_number=f"99{suffix:08d}",
            bank_name="Test Bank",
            account_name=f"PAYSPLIT/{full_name.upper()}",
            provider_account_id=f"dva_{_digest(email)[:12]}",
            provider_customer_code=f"CUS_{_digest(email)[12:26]}",
        )

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        if not signature:
            return False
        expected = fake_signature(raw_body)
        return hmac.compare_digest(expected, signature)


class FakeKycProvider:
    name = "fake-dojah"

    def verify_bvn(self, bvn: str, *, full_name: str) -> IdentityCheckResult:
        verified = bvn == FAKE_BVN
        return IdentityCheckResult(
            verified=verified,
            reference=f"bvn_{_digest(bvn)[:16]}",
            message="verified" if verified else "bvn does not match any record",
            detail={"last4": bvn[-4:]},
        )

    def verify_nin(self, nin: str, *, full_name: str) -> IdentityCheckResult:
        verified = nin == FAKE_NIN
        return IdentityCheckResult(
            verified=verified,
            reference=f"nin_{_digest(nin)[:16]}",
            message="verified" if verified else "nin does not match any record",
            detail={"last4": nin[-4:]},
        )

    def liveness_session(self, *, user_id: str, reference: str) -> dict:
        return {"reference": reference, "widget_url": f"https://kyc.example/session/{reference}"}

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        if not signature:
            return False
        return hmac.compare_digest(fake_signature(raw_body), signature)


class FakeEmailProvider:
    name = "fake-resend"

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fail_next = 0

    def send(self, *, to: str, subject: str, html: str, text: str | None = None) -> str:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError("simulated email failure")
        message_id = f"email_{len(self.sent) + 1}"
        self.sent.append(
            {"id": message_id, "to": to, "subject": subject, "html": html, "text": text}
        )
        return message_id

    def last_to(self, address: str) -> dict | None:
        for message in reversed(self.sent):
            if message["to"] == address:
                return message
        return None
