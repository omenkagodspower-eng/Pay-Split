"""A wallet-only cycle that loses its worker must still reach a terminal state.

Wallet postings commit before dispatch, so a worker that dies between the commit and
_finalise leaves money correctly moved but the cycle executing, with no beneficiary
transfer for due_transfers to pick up. Only pending_cycles selecting stale executing
cycles can rescue it, and the rescue must not post the wallet move twice.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app.models.cycle import PayCycle
from app.models.enums import PayCycleStatus
from app.models.ops import OutboxMessage
from app.services import execution_service, scheduler
from tests.conftest import auth_headers, fund_salary, wallet_id_for


def _account(client, headers) -> dict:
    response = client.post("/api/v1/collection-account", headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _rule(client, headers, items) -> None:
    response = client.post(
        "/api/v1/split-rules",
        json={"name": "Wallet only", "mode": "percentage", "activate": True, "items": items},
        headers=headers,
    )
    assert response.status_code == 201, response.text


def _wallet_balance(client, headers, kind: str = "savings") -> int:
    wallet_id = wallet_id_for(client, headers, kind)
    response = client.get(f"/api/v1/wallets/{wallet_id}/balance", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["balance_minor"]


def test_a_wallet_only_cycle_survives_losing_its_worker(client, session, monkeypatch):
    headers = auth_headers(client)
    account = _account(client, headers)
    savings = wallet_id_for(client, headers)
    _rule(
        client,
        headers,
        [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
    )

    def _died(*args, **kwargs):
        raise RuntimeError("worker died before finalisation")

    monkeypatch.setattr(execution_service, "_finalise", _died)
    fund_salary(
        client, account["account_number"], amount_kobo=2_000_000, reference="wallet-only"
    )
    monkeypatch.undo()
    session.rollback()

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.EXECUTING
    moved = _wallet_balance(client, headers)
    assert moved == 2_000_000

    assert cycle not in scheduler.pending_cycles(session)

    cycle.execution_started_at = datetime.now(UTC) - timedelta(seconds=3600)
    session.commit()
    assert cycle in scheduler.pending_cycles(session)

    summary = scheduler.run_tick(session, worker_id="recovery-test")
    assert summary["cycles_processed"] >= 1, summary
    # run_tick leaves its work pending in this session; committing here publishes it,
    # a rollback would discard the very status the recovery just wrote.
    session.commit()

    session.expire_all()
    recovered = session.scalar(sa.select(PayCycle))
    assert recovered.status is PayCycleStatus.COMPLETED
    assert recovered.executed_at is not None
    assert _wallet_balance(client, headers) == moved

    sent = session.scalars(
        sa.select(OutboxMessage).where(OutboxMessage.template == "split_completed")
    ).all()
    assert len(sent) == 1
