"""Webhook transaction safety.

The webhook endpoint records the event, then applies the event's business effect.
The second half can fail at the database level — a deadlock, a serialisation failure,
a constraint — and a database error aborts the whole transaction, so every later
statement is refused with "current transaction is aborted". The flush that recorded
the failure used to raise that instead: the cause was replaced by its own consequence
and nothing was written at all.

These tests use real PostgreSQL and real aborted transactions, because the failure
mode is PostgreSQL's transaction-abort semantics and a mock cannot reproduce it.
"""

from __future__ import annotations

import logging
import threading
import time
from unittest.mock import patch

import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.cycle import PayCycle, Transfer
from app.models.enums import TransferStatus, WebhookStatus
from app.models.ledger import LedgerTransaction
from app.models.ops import WebhookEvent
from app.services import webhook_service
from tests.conftest import charge_payload, signed_paystack_webhook
from tests.test_money_concurrency import _account, _failed_once_transfer, _rule

ABORTED = "current transaction is aborted"


def transient_failure() -> Exception:
    """A real serialization failure, in the shape SQLAlchemy raises it.

    SQLSTATE 40001 is what PostgreSQL reports when a concurrent transaction wins a
    race. Nothing about the request is wrong, and the same statement may succeed if
    it is run again, which is exactly the case a retry has to survive.
    """
    import psycopg

    return sa.exc.OperationalError(
        "UPDATE transfers ...",
        {},
        psycopg.errors.SerializationFailure(
            "could not serialize access due to concurrent update"
        ),
    )


def _success_event(reference: str, event_id: int = 9101) -> dict:
    return {
        "event": "transfer.success",
        "data": {"id": event_id, "reference": reference, "status": "success"},
    }


def _transfer_events(session) -> list[WebhookEvent]:
    session.expire_all()
    return list(
        session.scalars(
            sa.select(WebhookEvent).where(WebhookEvent.event_type == "transfer.success")
        )
    )


def _ledger_count(session) -> int:
    return session.scalar(sa.select(sa.func.count()).select_from(LedgerTransaction))


def _wait_until_a_backend_waits_on_the_transfer(timeout: float = 15.0) -> bool:
    """Wait until some other backend is blocked on a lock held for the transfer row.

    Row waits show up as a ``transactionid`` lock, which carries no relation, so the
    check is on the waiting backend and the statement it is stuck in.
    """
    probe = get_session_factory()()
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            waiting = probe.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' "
                    "AND pid <> pg_backend_pid() "
                    "AND query LIKE '%FROM transfers%'"
                )
            )
            probe.rollback()
            if waiting:
                return True
            time.sleep(0.02)
        return False
    finally:
        probe.close()


def test_a_deadlock_in_processing_keeps_the_original_error(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The failure seen in a live run, reproduced deterministically.

    The webhook takes the cycle, then the transfer. A worker holding the transfer and
    then asking for the cycle closes the loop, and PostgreSQL aborts one of them. When
    the webhook is the victim, its error must survive: the event is recorded as failed
    with the deadlock, not with the "transaction is aborted" error that the recording
    flush used to raise.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    transfer_id = transfer.id
    cycle_id = transfer.pay_cycle_id
    ledger_before = _ledger_count(session)
    ledger_id_before = transfer.ledger_transaction_id

    intruder = get_session_factory()()
    try:
        # A long deadlock_timeout keeps the intruder from being the one PostgreSQL
        # aborts: the webhook, on the server default, detects the cycle and dies.
        intruder.execute(sa.text("SET LOCAL deadlock_timeout = '30s'"))
        # Hold the transfer row, the way a dispatch worker does mid-flight.
        intruder.execute(
            sa.text("UPDATE transfers SET last_error = 'held by another worker' WHERE id = :id"),
            {"id": transfer_id},
        )

        outcome: dict = {}

        def send() -> None:
            outcome["response"] = signed_paystack_webhook(client, _success_event(reference))

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        assert _wait_until_a_backend_waits_on_the_transfer(), (
            "the webhook never queued for the transfer row"
        )

        # Ask for the cycle the webhook is holding: the loop is closed.
        intruder.execute(
            sa.text("SELECT id FROM pay_cycles WHERE id = :id FOR UPDATE"),
            {"id": cycle_id},
        )
        thread.join(timeout=30)
        assert not thread.is_alive(), "the webhook request never returned"
    finally:
        intruder.rollback()
        intruder.close()

    response = outcome["response"]
    # A deadlock says nothing about the request, so the provider is asked to try
    # again rather than told the event is handled.
    assert response["status_code"] == 503, response
    assert response["json"]["outcome"] == WebhookStatus.FAILED.value, response
    assert response["json"]["status"] == "retry", response

    events = _transfer_events(session)
    assert len(events) == 1, events
    event = events[0]
    assert event.status is WebhookStatus.FAILED
    # The cause, kept instead of replaced by the abort that used to mask it.
    assert "deadlock" in event.error.lower(), event.error
    assert ABORTED not in event.error.lower(), event.error

    # The aborted attempt committed nothing.
    session.expire_all()
    settled = session.get(Transfer, transfer_id)
    assert settled is not None
    assert settled.status is TransferStatus.PENDING
    assert settled.ledger_transaction_id == ledger_id_before, "the failed attempt posted"
    assert settled.last_error != "held by another worker"
    assert _ledger_count(session) == ledger_before
    cycle = session.get(PayCycle, cycle_id)
    assert cycle is not None


def test_a_failure_to_store_the_event_keeps_the_original_error(
    client, bvn_user, session, caplog
):
    """A store that fails before an event exists must not fail in the handler too.

    ``store_event`` runs inside the attempt, so it can raise before there is an event
    to read an identity from. The handler used to read ``event.provider_event_id``
    there, which raised UnboundLocalError and replaced the database error with a
    failure of the logging itself. The original error has to survive, both in the log
    and on the event the attempt records.
    """
    account = _account(client, bvn_user)
    payload = charge_payload(account["account_number"], 2_000_000, "store-fails-1")
    key = webhook_service._event_key("charge.success", payload["data"])
    real_store = webhook_service.store_event
    calls = {"count": 0}

    def store_that_fails_once(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise transient_failure()
        return real_store(*args, **kwargs)

    with patch.object(webhook_service, "store_event", store_that_fails_once):
        with caplog.at_level(logging.ERROR):
            response = signed_paystack_webhook(client, payload)

    # The attempt failed, and the handler then stored the event to record the failure.
    assert calls["count"] == 2, calls
    assert response["status_code"] == 503, response
    assert response["json"]["outcome"] == WebhookStatus.FAILED.value, response

    failures = [
        record
        for record in caplog.records
        if "failed to process event" in record.getMessage()
    ]
    assert failures, [record.getMessage() for record in caplog.records]
    # The identity comes from the payload, because there is no event to read it from.
    assert key in failures[0].getMessage(), failures[0].getMessage()
    assert failures[0].exc_info is not None, "the original error was not logged"
    assert failures[0].exc_info[0] is sa.exc.OperationalError, failures[0].exc_info[0]
    assert "UnboundLocalError" not in repr(failures[0].exc_info)

    session.expire_all()
    event = session.scalar(
        sa.select(WebhookEvent).where(WebhookEvent.provider_event_id == key)
    )
    assert event is not None, "the failed attempt was not recorded"
    assert event.status is WebhookStatus.FAILED, event.status
    assert "serialize" in (event.error or ""), event.error


def test_a_database_error_in_processing_is_recorded_not_masked(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """A plain database error, with no deadlock involved.

    The business call writes, then fails with a real PostgreSQL error. The write must
    not survive, and the recorded reason must be the error that happened.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    transfer_id = transfer.id
    ledger_before = _ledger_count(session)
    ledger_id_before = transfer.ledger_transaction_id

    def exploding(session_, event_type, data):
        # A partial write: it must be rolled back with the failed attempt.
        session_.execute(
            sa.text(
                "UPDATE transfers SET last_error = 'partial write' "
                "WHERE provider_reference = :ref"
            ),
            {"ref": str(data["reference"])},
        )
        # A real server-side error aborts the transaction, exactly as a deadlock does.
        session_.execute(sa.text("SELECT 1 / 0"))

    monkeypatch.setattr(webhook_service, "_handle_transfer", exploding)

    response = signed_paystack_webhook(client, _success_event(reference))
    assert response["status_code"] == 200, response
    assert response["json"]["outcome"] == WebhookStatus.FAILED.value, response

    events = _transfer_events(session)
    assert len(events) == 1, events
    event = events[0]
    assert event.status is WebhookStatus.FAILED
    assert "division by zero" in event.error.lower(), event.error
    assert ABORTED not in event.error.lower(), event.error

    session.expire_all()
    settled = session.get(Transfer, transfer_id)
    assert settled is not None
    assert settled.last_error != "partial write", "the failed attempt committed its partial write"
    assert settled.ledger_transaction_id == ledger_id_before, "the failed attempt posted"
    assert _ledger_count(session) == ledger_before


def test_a_failure_that_may_pass_is_retried_by_the_next_delivery(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """A failed attempt is picked up again, and finishes the work once.

    The event is stored once, but a failure is not a decision: the delivery is
    answered with a retry, and the same event arriving again is processed. The
    second attempt settles the transfer exactly once.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    transfer_id = transfer.id
    ledger_before = _ledger_count(session)

    def exploding(session_, event_type, data):
        raise transient_failure()

    monkeypatch.setattr(webhook_service, "_handle_transfer", exploding)
    first = signed_paystack_webhook(client, _success_event(reference))
    assert first["status_code"] == 503, first
    assert first["json"]["outcome"] == WebhookStatus.FAILED.value, first

    events = _transfer_events(session)
    assert len(events) == 1, events
    assert events[0].status is WebhookStatus.FAILED

    # Same event, delivered again, with processing now working.
    monkeypatch.undo()
    second = signed_paystack_webhook(client, _success_event(reference))
    assert second["status_code"] == 200, second
    assert second["json"]["duplicate"] is True, second
    assert second["json"]["outcome"] == WebhookStatus.PROCESSED.value, second

    events = _transfer_events(session)
    assert len(events) == 1, events
    assert events[0].status is WebhookStatus.PROCESSED
    assert events[0].error is None, "the stale failure reason was left on the event"

    session.expire_all()
    settled = session.get(Transfer, transfer_id)
    assert settled is not None
    # The retry applies the answer it was given, and the late-success rule still
    # holds: this payout was already reversed, so the success is parked for a person
    # rather than booked. Retrying must not become a way around that.
    assert settled.status is TransferStatus.RECONCILIATION_REQUIRED, settled.status
    assert settled.reversal_transaction_id is not None
    assert settled.reconciliation_detail
    assert _ledger_count(session) == ledger_before, "the retry posted a second commitment"


def test_a_late_success_still_parks_the_transfer_for_reconciliation(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The failure handling must not have loosened the rule it protects.

    The funds were returned, so a success arriving now is a conflict for a person to
    resolve, not a booking. This is the protection the whole late-success path is
    about, asserted through the endpoint whose error handling changed.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    transfer_id = transfer.id
    ledger_before = _ledger_count(session)

    response = signed_paystack_webhook(client, _success_event(reference))
    assert response["status_code"] == 200, response
    assert response["json"]["outcome"] == WebhookStatus.PROCESSED.value, response

    events = _transfer_events(session)
    assert len(events) == 1, events
    assert events[0].status is WebhookStatus.PROCESSED

    session.expire_all()
    settled = session.get(Transfer, transfer_id)
    assert settled is not None
    assert settled.status is TransferStatus.RECONCILIATION_REQUIRED, settled.status
    assert settled.reversal_transaction_id is not None
    assert settled.reconciliation_detail, "the conflict must be recorded for review"
    assert _ledger_count(session) == ledger_before, "a late success posted a commitment"
