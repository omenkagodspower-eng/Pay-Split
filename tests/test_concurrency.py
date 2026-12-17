"""Concurrency: the guarantees have to survive two workers arriving at once.

Single-threaded tests prove logic; these prove the database is doing the work.
"""

from __future__ import annotations

import threading

import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.db.session import get_session_factory
from app.main import app
from app.models.cycle import PayCycle
from app.models.enums import EntryDirection, LedgerAccountKind, TransactionKind
from app.models.ledger import LedgerTransaction
from app.services import ledger
from tests.conftest import charge_payload, signed_paystack_webhook


def _in_threads(target, count: int = 2, timeout: int = 60):
    results: list = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(count)

    def run(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            results.append(target(index))
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
    return results, errors


def test_the_same_webhook_delivered_twice_at_once_creates_one_cycle(
    client, bvn_user, session, collection_account_unused=None
):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    payload = charge_payload(account["account_number"], 2_000_000, "race-ref-1")

    # A TestClient is not thread safe: two threads sharing one can have a request
    # torn down mid-flight, which leaves the transaction it was writing open and the
    # event row locked behind it. Each delivery gets its own client, so the test
    # exercises concurrent deliveries rather than concurrent use of one client.
    def deliver(_index: int) -> dict:
        with TestClient(app) as own_client:
            return signed_paystack_webhook(own_client, payload)

    results, errors = _in_threads(deliver)

    assert not errors, errors
    # One delivery does the work. The other either sees it already done (200,
    # duplicate) or is told the event is being processed and to come back (503):
    # both are honest, and neither runs the money work beside the first.
    statuses = sorted(item["status_code"] for item in results)
    assert statuses in ([200, 200], [200, 503]), results
    outcomes = sorted(item["json"]["outcome"] for item in results)
    assert outcomes.count("processed") == 1, outcomes

    session.expire_all()
    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 1
    inflows = session.scalars(
        sa.select(LedgerTransaction).where(
            LedgerTransaction.kind == TransactionKind.SALARY_INFLOW
        )
    ).all()
    assert len(inflows) == 1
    ledger.assert_book_balanced(session)


def test_two_salaries_for_one_period_arriving_together_produce_one_cycle(
    client, bvn_user, session
):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    first = charge_payload(account["account_number"], 2_000_000, "race-ref-a")
    second = charge_payload(account["account_number"], 2_000_000, "race-ref-b")

    def deliver(index: int):
        return signed_paystack_webhook(client, first if index == 0 else second)

    results, errors = _in_threads(deliver)
    assert not errors, errors
    assert all(item["status_code"] == 200 for item in results), results

    session.expire_all()
    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 1
    inflows = session.scalars(
        sa.select(LedgerTransaction).where(
            LedgerTransaction.kind == TransactionKind.SALARY_INFLOW
        )
    ).all()
    assert len(inflows) == 1
    ledger.assert_book_balanced(session)


def test_the_same_idempotency_key_posted_twice_at_once_writes_one_transaction(session):
    left = ledger.get_or_create_system_account(
        session, "test:race-left", LedgerAccountKind.SUSPENSE
    )
    right = ledger.get_or_create_system_account(
        session, "test:race-right", LedgerAccountKind.SUSPENSE
    )
    session.commit()
    left_id, right_id = left.id, right.id

    def post(index: int):
        factory = get_session_factory()
        db = factory()
        try:
            transaction = ledger.post_transaction(
                db,
                kind=TransactionKind.ADJUSTMENT,
                reference=f"race:{index}",
                idempotency_key="race-key",
                postings=[
                    ledger.Posting(left_id, EntryDirection.DEBIT, 5_000),
                    ledger.Posting(right_id, EntryDirection.CREDIT, 5_000),
                ],
            )
            db.commit()
            return str(transaction.id)
        finally:
            db.close()

    results, errors = _in_threads(post)
    assert not errors, errors
    assert len(set(results)) == 1  # both callers saw the same transaction

    session.expire_all()
    rows = session.scalars(
        sa.select(LedgerTransaction).where(LedgerTransaction.idempotency_key == "race-key")
    ).all()
    assert len(rows) == 1
    assert ledger.account_balance(session, left_id) == -5_000
    assert ledger.account_balance(session, right_id) == 5_000
