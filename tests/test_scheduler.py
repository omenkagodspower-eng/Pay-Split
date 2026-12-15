"""Pay-cycle processing: concurrency, recovery and retries.

The concurrency test runs two ticks in parallel threads against the same database.
That is the only way to show the guarantee is real: application-level flags would
pass a single-threaded test and fail here.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.collection import CollectionAccount
from app.models.cycle import PayCycle, Transfer
from app.models.enums import PayCycleStatus, TransferStatus
from app.models.ops import Job, OutboxMessage
from app.services import collection_service, scheduler
from tests.conftest import INTERNAL_JOB_SECRET, wallet_id_for


def _prepare(client, headers, *, percentage_to_wallet: int = 100) -> dict:
    """An account, a beneficiary-free rule and a recorded inflow, not yet split."""
    account = client.post("/api/v1/collection-account", headers=headers).json()
    savings = wallet_id_for(client, headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "All to savings",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "wallet",
                    "target_id": savings,
                    "percentage": f"{percentage_to_wallet}.00",
                }
            ],
        },
    )
    assert rule.status_code == 201, rule.text
    return account


def _record_inflow(session, account_id, amount_kobo: int, reference: str):
    account = session.get(CollectionAccount, account_id)
    assert account is not None
    result = collection_service.record_inflow(
        session,
        account=account,
        amount_minor=amount_kobo,
        provider_reference=reference,
        paid_at=datetime(2026, 12, 15, 9, 0, tzinfo=UTC),
    )
    session.commit()
    return result.cycle


def test_tick_processes_a_pending_cycle(client, bvn_user, session):
    account = _prepare(client, bvn_user)
    cycle = _record_inflow(session, account["id"], 2_000_000, "tick-ref-1")
    assert cycle.status is PayCycleStatus.PENDING

    summary = scheduler.run_tick(session, worker_id="test-worker")
    session.commit()

    assert summary["cycles_processed"] == 1
    session.expire_all()
    refreshed = session.get(PayCycle, cycle.id)
    assert refreshed.status is PayCycleStatus.COMPLETED
    assert refreshed.distributed_minor == 2_000_000

    jobs = session.scalars(sa.select(Job)).all()
    assert any(job.name == "execute-cycle" and job.status == "completed" for job in jobs)


def test_a_second_tick_does_not_process_the_cycle_again(client, bvn_user, session):
    account = _prepare(client, bvn_user)
    cycle = _record_inflow(session, account["id"], 2_000_000, "tick-ref-2")

    scheduler.run_tick(session, worker_id="worker-1")
    session.commit()
    second = scheduler.run_tick(session, worker_id="worker-2")
    session.commit()

    assert second["cycles_processed"] == 0
    session.expire_all()
    assert session.get(PayCycle, cycle.id).distributed_minor == 2_000_000
    wallet_id = wallet_id_for(client, bvn_user)
    assert client.get(f"/api/v1/wallets/{wallet_id}/balance", headers=bvn_user).json()[
        "balance_minor"
    ] == 2_000_000


def test_concurrent_ticks_execute_a_cycle_once(client, bvn_user, session):
    account = _prepare(client, bvn_user)
    cycle = _record_inflow(session, account["id"], 2_000_000, "tick-ref-3")

    results: list[dict] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker(name: str) -> None:
        factory = get_session_factory()
        db = factory()
        try:
            barrier.wait(timeout=10)
            results.append(scheduler.run_tick(db, worker_id=name))
            db.commit()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
            db.rollback()
        finally:
            db.close()

    threads = [threading.Thread(target=worker, args=(f"worker-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors
    assert sum(result["cycles_processed"] for result in results) == 1

    session.expire_all()
    refreshed = session.get(PayCycle, cycle.id)
    assert refreshed.distributed_minor == 2_000_000
    wallet_id = wallet_id_for(client, bvn_user)
    assert client.get(f"/api/v1/wallets/{wallet_id}/balance", headers=bvn_user).json()[
        "balance_minor"
    ] == 2_000_000


def test_stale_execution_is_recovered(client, bvn_user, session):
    account = _prepare(client, bvn_user)
    cycle = _record_inflow(session, account["id"], 2_000_000, "tick-ref-4")

    # A worker claimed it and never came back.
    cycle.status = PayCycleStatus.EXECUTING
    cycle.execution_started_at = datetime.now(UTC) - timedelta(hours=1)
    session.commit()

    summary = scheduler.run_tick(session, worker_id="recoverer")
    session.commit()

    assert summary["cycles_recovered"] == 1
    assert summary["cycles_processed"] == 1
    session.expire_all()
    assert session.get(PayCycle, cycle.id).status is PayCycleStatus.COMPLETED


def test_fresh_claim_is_not_stolen(client, bvn_user, session):
    account = _prepare(client, bvn_user)
    cycle = _record_inflow(session, account["id"], 2_000_000, "tick-ref-5")
    cycle.status = PayCycleStatus.EXECUTING
    cycle.execution_started_at = datetime.now(UTC)
    session.commit()

    summary = scheduler.run_tick(session, worker_id="intruder")
    session.commit()
    assert summary["cycles_recovered"] == 0
    assert summary["cycles_processed"] == 0


def test_tick_retries_due_transfers(client, bvn_user, session, make_beneficiary):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    beneficiary = make_beneficiary(bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "All to beneficiary",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "100.00",
                }
            ],
        },
    )
    cycle = _record_inflow(session, account["id"], 2_000_000, "tick-ref-6")
    scheduler.run_tick(session, worker_id="worker")
    session.commit()

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    # Pretend the first attempt was uncertain and is now due for verification.
    transfer.status = TransferStatus.PENDING
    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()

    summary = scheduler.run_tick(session, worker_id="worker")
    session.commit()
    assert summary["transfers_processed"] >= 1
    session.expire_all()
    assert session.get(Transfer, transfer.id).status is TransferStatus.SUCCESS
    del cycle


def test_tick_delivers_queued_email(client, bvn_user, session, email_provider):
    from app.services import notification_service

    notification_service.enqueue(
        session,
        template="kyc_verified",
        recipient="ada@example.com",
        context={"name": "Ada", "tier": "bvn"},
    )
    session.commit()

    summary = scheduler.run_tick(session, worker_id="worker")
    session.commit()

    assert summary["emails_sent"] >= 1
    assert email_provider.last_to("ada@example.com") is not None
    unsent = session.scalars(
        sa.select(OutboxMessage).where(OutboxMessage.sent_at.is_(None))
    ).all()
    assert unsent == []


def test_email_failure_is_recorded_and_retried_later(client, session, email_provider):
    from app.services import notification_service

    email_provider.fail_next = 1
    notification_service.enqueue(
        session,
        template="kyc_verified",
        recipient="ada@example.com",
        context={"name": "Ada", "tier": "bvn"},
    )
    session.commit()

    first = scheduler.run_tick(session, worker_id="worker")
    session.commit()
    assert first["emails_failed"] == 1

    second = scheduler.run_tick(session, worker_id="worker")
    session.commit()
    assert second["emails_sent"] == 1


def test_internal_endpoint_requires_the_shared_secret(client):
    assert client.post("/api/v1/internal/jobs/tick").status_code == 403
    assert (
        client.post(
            "/api/v1/internal/jobs/tick", headers={"X-Internal-Secret": "wrong"}
        ).status_code
        == 403
    )
    ok = client.post(
        "/api/v1/internal/jobs/tick", headers={"X-Internal-Secret": INTERNAL_JOB_SECRET}
    )
    assert ok.status_code == 200
    assert "cycles_processed" in ok.json()


def test_status_endpoint_reports_work(client, bvn_user, session):
    account = _prepare(client, bvn_user)
    _record_inflow(session, account["id"], 2_000_000, "tick-ref-7")
    body = client.get(
        "/api/v1/internal/jobs/status", headers={"X-Internal-Secret": INTERNAL_JOB_SECRET}
    ).json()
    assert body["pending_cycles"] == 1
