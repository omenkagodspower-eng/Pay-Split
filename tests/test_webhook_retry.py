"""Recovering a charge webhook that failed for a reason that may pass.

A salary notification that dies on a deadlock used to be answered with 200 and
recorded as failed, which told Paystack to stop retrying: the money had arrived and
nothing in the system would ever look at it again. The endpoint now answers a
transient failure with 503 and leaves the event retryable, so the provider's own
retry finishes the work.

These tests run on PostgreSQL because the properties under test are the database's:
the period constraint that makes an inflow unique, the cycle claim that makes
execution single-runner, and the transaction that a deadlock aborts.
"""

from __future__ import annotations

import threading

import psycopg
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.main import app
from app.models.cycle import PayCycle, Transfer
from app.models.enums import PayCycleStatus, WebhookStatus
from app.models.ledger import LedgerTransaction
from app.models.ops import WebhookEvent
from app.services import execution_service, ledger, webhook_service
from tests.conftest import charge_payload, signed_paystack_webhook
from tests.test_money_concurrency import _rule


def transient_failure() -> Exception:
    """A real serialization failure, in the shape SQLAlchemy raises it.

    SQLSTATE 40001 is PostgreSQL saying a concurrent transaction won the race. The
    request is not wrong and the statement may succeed if it is run again.
    """
    return sa.exc.OperationalError(
        "UPDATE transfers ...",
        {},
        psycopg.errors.SerializationFailure(
            "could not serialize access due to concurrent update"
        ),
    )


def _account_with_a_rule(client, bvn_user, make_beneficiary) -> str:
    """A collection account whose owner has a rule, so the split can run."""
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    return account["account_number"]


def _inflows(session) -> list[LedgerTransaction]:
    session.expire_all()
    return list(
        session.scalars(
            sa.select(LedgerTransaction).where(LedgerTransaction.kind == "salary_inflow")
        )
    )


def _count(session, model) -> int:
    session.expire_all()
    return session.scalar(sa.select(sa.func.count()).select_from(model))


def _only_event(session) -> WebhookEvent:
    session.expire_all()
    events = list(session.scalars(sa.select(WebhookEvent)))
    assert len(events) == 1, events
    return events[0]


def test_a_transient_failure_before_the_inflow_commits_is_retried(
    client, bvn_user, session, make_beneficiary, monkeypatch
):
    """Nothing was written, so the retry does the whole job."""
    number = _account_with_a_rule(client, bvn_user, make_beneficiary)
    payload = charge_payload(number, 4_000_000, "sal-retry-1")

    def boom(*args, **kwargs):
        raise transient_failure()

    monkeypatch.setattr(webhook_service.collection_service, "record_inflow", boom)
    first = signed_paystack_webhook(client, payload)

    assert first["status_code"] == 503, first
    assert first["json"]["status"] == "retry", first
    assert first["json"]["outcome"] == WebhookStatus.FAILED.value, first

    event = _only_event(session)
    assert event.status is WebhookStatus.FAILED
    assert "could not serialize" in (event.error or "").lower(), event.error
    assert _count(session, PayCycle) == 0, "a failed attempt booked a cycle"
    assert _inflows(session) == [], "a failed attempt booked the salary"

    # The provider retries, with processing working again.
    monkeypatch.undo()
    second = signed_paystack_webhook(client, payload)

    assert second["status_code"] == 200, second
    assert second["json"]["outcome"] == WebhookStatus.PROCESSED.value, second

    event = _only_event(session)
    assert event.status is WebhookStatus.PROCESSED
    assert event.error is None

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.COMPLETED, cycle.status
    assert cycle.gross_in_minor == 4_000_000

    inflows = _inflows(session)
    assert len(inflows) == 1, inflows
    assert inflows[0].amount_minor == 4_000_000


def test_a_transient_failure_after_the_inflow_commits_is_retried_safely(
    client, bvn_user, session, make_beneficiary, monkeypatch
):
    """The salary is already booked, so the retry must finish the split, not rebook.

    This is the case that used to be unrecoverable: the inflow had committed, the
    split had not, the endpoint said 200 and the event said failed. The retry has to
    execute the pending cycle without crediting the salary a second time.
    """

    def boom(*args, **kwargs):
        raise transient_failure()

    monkeypatch.setattr(webhook_service.execution_service, "execute_cycle", boom)
    number = _account_with_a_rule(client, bvn_user, make_beneficiary)
    payload = charge_payload(number, 4_000_000, "sal-retry-2")
    first = signed_paystack_webhook(client, payload)

    assert first["status_code"] == 503, first
    assert first["json"]["status"] == "retry", first

    # The inflow is durable; the split never ran.
    inflows = _inflows(session)
    assert len(inflows) == 1, inflows
    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.PENDING, cycle.status
    assert _only_event(session).status is WebhookStatus.FAILED

    monkeypatch.undo()
    second = signed_paystack_webhook(client, payload)

    assert second["status_code"] == 200, second
    assert second["json"]["outcome"] == WebhookStatus.PROCESSED.value, second
    assert second["json"]["detail"]["recovered"] is True, second

    # Still one salary, and now a completed cycle.
    assert len(_inflows(session)) == 1
    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.COMPLETED, cycle.status
    assert _only_event(session).status is WebhookStatus.PROCESSED


def test_a_duplicate_delivery_after_success_is_terminal(
    client, bvn_user, session, make_beneficiary
):
    """Processed work is never run again, however often it is delivered."""
    number = _account_with_a_rule(client, bvn_user, make_beneficiary)
    payload = charge_payload(number, 4_000_000, "sal-dupe-1")
    first = signed_paystack_webhook(client, payload)
    assert first["json"]["outcome"] == WebhookStatus.PROCESSED.value, first

    ledger_before = _count(session, LedgerTransaction)
    transfers_before = _count(session, Transfer)

    for _ in range(3):
        again = signed_paystack_webhook(client, payload)
        assert again["status_code"] == 200, again
        assert again["json"]["duplicate"] is True, again
        assert again["json"]["outcome"] == WebhookStatus.IGNORED.value, again

    assert _only_event(session).status is WebhookStatus.PROCESSED
    assert len(_inflows(session)) == 1
    assert _count(session, LedgerTransaction) == ledger_before
    assert _count(session, Transfer) == transfers_before


def test_concurrent_deliveries_do_not_process_the_same_event_at_once(
    client, bvn_user, session, make_beneficiary
):
    """Two simultaneous deliveries of one event: one does the work, one waits."""
    number = _account_with_a_rule(client, bvn_user, make_beneficiary)
    payload = charge_payload(number, 4_000_000, "sal-race-1")
    results: list[dict] = []
    lock = threading.Lock()

    def deliver() -> None:
        # A TestClient is not thread safe, and a request torn down mid-flight leaves
        # the transaction it was writing open with the event row locked behind it, so
        # each delivery drives the app through its own client.
        with TestClient(app) as own_client:
            response = signed_paystack_webhook(own_client, payload)
        with lock:
            results.append(response)

    threads = [threading.Thread(target=deliver, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "a delivery never returned"

    assert len(results) == 2, results
    outcomes = sorted(result["json"]["outcome"] for result in results)
    # One processed it. The other either saw the finished work or was told to come
    # back; it never ran the money work beside it.
    assert outcomes.count(WebhookStatus.PROCESSED.value) == 1, outcomes
    assert outcomes.count(WebhookStatus.IGNORED.value) + outcomes.count(
        WebhookStatus.FAILED.value
    ) == 1, outcomes

    # Exactly one salary, one cycle, and the split run once.
    assert len(_inflows(session)) == 1
    assert _count(session, PayCycle) == 1
    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.COMPLETED, cycle.status


def test_repeated_retries_never_double_the_inflow_reservations_or_ledger(
    client, bvn_user, session, make_beneficiary
):
    """A payment that keeps failing and being retried books its money once."""
    number = _account_with_a_rule(client, bvn_user, make_beneficiary)
    payload = charge_payload(number, 4_000_000, "sal-retry-3")

    def boom(*args, **kwargs):
        raise transient_failure()

    original = execution_service.execute_cycle

    with _patched(webhook_service.execution_service, "execute_cycle", boom):
        first = signed_paystack_webhook(client, payload)
    assert first["status_code"] == 503, first
    assert len(_inflows(session)) == 1, "the salary was not booked once"

    # Every later retry finds the salary booked and fails before the split.
    baseline = _count(session, LedgerTransaction)
    for _ in range(2):
        with _patched(webhook_service.execution_service, "execute_cycle", boom):
            retry = signed_paystack_webhook(client, payload)
        assert retry["status_code"] == 503, retry
        assert len(_inflows(session)) == 1, "a retry booked the salary again"
        assert _count(session, LedgerTransaction) == baseline, "a retry posted money"

    response = signed_paystack_webhook(client, payload)
    assert response["status_code"] == 200, response
    assert response["json"]["outcome"] == WebhookStatus.PROCESSED.value, response

    assert len(_inflows(session)) == 1
    assert _count(session, PayCycle) == 1
    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.COMPLETED, cycle.status
    assert _count(session, LedgerTransaction) > baseline, "the split never posted"

    # The book balances, and the retries left no second copy of anything.
    ledger.assert_book_balanced(session)
    assert original is execution_service.execute_cycle, "the patch outlived its test"


class _patched:
    """Patch an attribute and always put it back, even if the request raises."""

    def __init__(self, target, name, value):
        self.target = target
        self.name = name
        self.value = value
        self.previous = None

    def __enter__(self):
        self.previous = getattr(self.target, self.name)
        setattr(self.target, self.name, self.value)
        return self

    def __exit__(self, *_exc):
        setattr(self.target, self.name, self.previous)
        return False
