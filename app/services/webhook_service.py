"""Provider webhooks.

Three properties matter more than speed here:

* **The signature is checked against the raw bytes.** Re-serialising a parsed body
  changes the bytes and breaks the digest, so the endpoint hands over exactly what
  arrived.
* **An event is stored once.** ``provider_event_id`` is unique, so a retried
  delivery is recognised and acknowledged without running the work again.
* **An event never moves money twice.** Even if storage and processing were
  bypassed, the pay cycle's ``(user_id, period_key)`` constraint and the transfer
  reference make a second distribution impossible.
"""

from __future__ import annotations

import hashlib
import uuid
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db_errors import is_transient_database_error
from app.core.errors import Conflict, NotFound, ValidationError
from app.core.logging import get_logger
from app.db.session import get_engine
from app.models.collection import CollectionAccount
from app.models.enums import PayCycleStatus, WebhookStatus
from app.models.ops import WebhookEvent
from app.providers.base import TransferOutcome
from app.services import (
    collection_service,
    execution_service,
    kyc_service,
    transfer_service,
)

logger = get_logger(__name__)

PAYSTACK = "paystack"
DOJAH = "dojah"

SUPPORTED_PAYSTACK_EVENTS = {
    "charge.success",
    "transfer.success",
    "transfer.failed",
    "transfer.reversed",
}


@dataclass
class WebhookResult:
    status: WebhookStatus
    duplicate: bool
    event_id: uuid.UUID | None
    detail: dict
    # Set when the attempt failed for a reason that may not recur, so the endpoint
    # answers with a retryable status instead of telling the provider it is done.
    transient: bool = False


# A stored event in either state has been decided. Anything else is an attempt that
# did not finish, and a later delivery of the same event may pick the work up again.
TERMINAL_EVENT_STATUSES = frozenset({WebhookStatus.PROCESSED, WebhookStatus.IGNORED})

# Namespace for the advisory lock that serialises deliveries of one event.
_ADVISORY_NAMESPACE = 0x5053  # "PS"


def _event_key(event_type: str, data: dict) -> str:
    """The complete identity of one event, as a fixed-length digest.

    The digest is taken over the whole identity rather than over a truncated prefix of
    it. A prefix would give two different events the same key whenever their
    identifiers share their first characters, and the key is the stored identifier of
    the event: the second event would be recognised as a duplicate of the first and
    never processed at all.
    """
    identifier = data.get("id") or data.get("reference") or data.get("event_id")
    if identifier is None:
        raise ValidationError("webhook payload has no event identifier")
    return hashlib.sha256(f"{event_type}:{identifier}".encode()).hexdigest()


def store_event(
    session: Session,
    *,
    provider: str,
    event_type: str,
    payload: dict,
    signature_verified: bool,
) -> tuple[WebhookEvent, bool]:
    """Insert the event once. Returns (event, created)."""
    data = payload.get("data") or {}
    key = _event_key(event_type, data)
    existing = session.scalar(
        sa.select(WebhookEvent).where(WebhookEvent.provider_event_id == key)
    )
    if existing is not None:
        return existing, False

    event = WebhookEvent(
        provider=provider,
        provider_event_id=key,
        event_type=event_type,
        signature_verified=signature_verified,
        status=WebhookStatus.RECEIVED,
        payload=payload,
    )
    try:
        with session.begin_nested():
            session.add(event)
            session.flush()
    except IntegrityError:
        # Lost the race with a concurrent delivery of the same event.
        existing = session.scalar(
            sa.select(WebhookEvent).where(WebhookEvent.provider_event_id == key)
        )
        assert existing is not None
        return existing, False
    return event, True


def _parse_paid_at(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _resolve_collection_account(session: Session, data: dict) -> CollectionAccount | None:
    """Find the user's dedicated account from the shapes Paystack sends."""
    candidates = []
    dedicated = data.get("dedicated_account") or {}
    if dedicated.get("account_number"):
        candidates.append(("account", str(dedicated["account_number"])))
    authorization = data.get("authorization") or {}
    if authorization.get("receiver_bank_account_number"):
        candidates.append(("account", str(authorization["receiver_bank_account_number"])))
    if authorization.get("sender_bank_account_number"):
        candidates.append(("account", str(authorization["sender_bank_account_number"])))
    customer = data.get("customer") or {}
    if customer.get("customer_code"):
        candidates.append(("customer", str(customer["customer_code"])))

    for kind, value in candidates:
        account = (
            collection_service.find_by_account_number(session, value)
            if kind == "account"
            else collection_service.find_by_customer_code(session, value)
        )
        if account is not None:
            return account
    return None


def _record_processing_failure(
    session: Session,
    *,
    provider: str,
    event_type: str,
    payload: dict,
    error: Exception,
    transient: bool,
) -> WebhookResult:
    """Record a failed attempt without overwriting a decision someone else made.

    A database error — a deadlock, a serialisation failure, a constraint — aborts the
    whole transaction, and PostgreSQL then refuses every later statement with "current
    transaction is aborted". The session is rolled back first, the event is stored
    again because the rollback removed the row the failed attempt had inserted, and
    the failure is written in a fresh transaction.

    The failure is written by one conditional UPDATE, never by reading the status and
    then writing it. The row decides, under its own lock, and the write lands only
    while the event is not terminal: ``processed`` and ``ignored`` are decisions, and
    a failing delivery has no standing to overturn either.

    What this does **not** provide is ownership fencing. A delivery that lost its
    event to another delivery cannot be detected with the current schema: there is no
    per-delivery token on the row, and a timestamp is not a token. Fencing that is a
    separate, migration-backed change that adds a ``claim_token`` column; until it
    lands, this write protects terminal decisions, not ownership of the event.

    Both the update and the read that explains a refusal are inside the same guard.
    If either fails, nothing is known about the event, so the attempt is reported as
    transient and the provider delivers again, rather than a database error escaping
    a path whose whole job is to record a failure.
    """
    session.rollback()
    event, _created = store_event(
        session,
        provider=provider,
        event_type=event_type,
        payload=payload,
        signature_verified=True,
    )
    found = None
    try:
        # The update writes the same row the attempt was working on, so it can be
        # held by a transaction this request does not own. Waiting on that forever
        # would hold the request open for as long as the holder lives; the wait
        # expires and the attempt is reported as retryable instead.
        session.execute(
            sa.text(f"SET LOCAL lock_timeout = '{int(CLAIM_LOCK_TIMEOUT_MS)}ms'")
        )
        recorded = session.execute(
            sa.update(WebhookEvent)
            .where(
                WebhookEvent.provider_event_id == event.provider_event_id,
                WebhookEvent.status.notin_(TERMINAL_EVENT_STATUSES),
            )
            .values(status=WebhookStatus.FAILED, error=str(error)[:300])
            .returning(WebhookEvent.id)
        ).first()
        if recorded is None:
            # The update was refused. This read explains the refusal; it authorises
            # nothing, and it is guarded like the write because a diagnostic that
            # raises would replace the original cause with its own.
            found = session.execute(
                sa.select(WebhookEvent.id, WebhookEvent.status).where(
                    WebhookEvent.provider_event_id == event.provider_event_id
                )
            ).first()
    except Exception:  # noqa: BLE001 - the failure record is best effort
        logger.exception(
            "could not record the failed webhook attempt for event %s",
            event.provider_event_id,
        )
        session.rollback()
        # Nothing was decided about the event: it keeps the state it had, and the
        # provider is told to deliver it again.
        return WebhookResult(
            status=WebhookStatus.FAILED,
            duplicate=False,
            event_id=None,
            detail={"reason": "the attempt could not be recorded"},
            transient=True,
        )

    if recorded is not None:
        return WebhookResult(
            status=WebhookStatus.FAILED,
            duplicate=False,
            event_id=recorded.id,
            detail={},
            transient=transient,
        )
    if found is None:
        # The row is gone: the rollback removed it and it could not be stored again.
        # Nothing is known about the event, so it must not be decided here.
        return WebhookResult(
            status=WebhookStatus.FAILED,
            duplicate=False,
            event_id=None,
            detail={"reason": "the event is no longer stored"},
            transient=True,
        )
    if found.status in TERMINAL_EVENT_STATUSES:
        # Another delivery finished this event while this one was failing. Its
        # decision stands, and this attempt must not overwrite it.
        return WebhookResult(
            status=found.status, duplicate=True, event_id=found.id, detail={}
        )
    # Defensive: the row changed between the refused write and the read.
    return WebhookResult(
        status=WebhookStatus.FAILED,
        duplicate=False,
        event_id=None,
        detail={"reason": "the event changed while the failure was being recorded"},
        transient=True,
    )

# How long a delivery waits for the stored event row before giving up and asking the
# provider to try again. Nothing about this wait is a business decision, so it must be
# short: a wait that never ends is a request that never returns and a row lock held by
# a connection nobody is using any more takes the whole event down with it.
CLAIM_LOCK_TIMEOUT_MS = 5_000


def _claim_stored_event(session: Session, event: WebhookEvent) -> WebhookEvent | None:
    """Re-read a stored event under its row lock, or None when it is already decided.

    A delivery whose event is already stored is either a duplicate of finished work
    or the retry of an attempt that failed. Reading the row again under the lock is
    what makes that decidable: two retries queue here, and the second one sees the
    state the first committed instead of working beside it.

    The wait is bounded. Another delivery of the same event never gets this far
    (the advisory lock turns it away before it touches a row), so a holder here is
    something else: a connection left idle in a transaction, a worker that died
    mid-request. Waiting on that forever would hold this request open for as long as
    the abandoned transaction lives, so the wait expires and the attempt is reported
    as a transient failure the provider can retry.
    """
    session.execute(
        sa.text(f"SET LOCAL lock_timeout = '{int(CLAIM_LOCK_TIMEOUT_MS)}ms'")
    )
    locked = session.scalar(
        sa.select(WebhookEvent).where(WebhookEvent.id == event.id).with_for_update()
    )
    # Back to the session's default for the rest of the work: the timeout above is
    # for the claim only.
    session.execute(sa.text("SET LOCAL lock_timeout = 0"))
    if locked is None or locked.status in TERMINAL_EVENT_STATUSES:
        return None
    return locked


def _event_lock_key(key: str) -> int:
    """A stable signed 32-bit key for the advisory lock of one event.

    The advisory lock takes a 32-bit key, so two distinct events can share one. That
    is harmless: events that collide take their turns instead of running at the same
    time, and neither is mistaken for the other, because the stored identity rather
    than this key is what decides whether an event has been seen.
    """
    value = zlib.crc32(key.encode("utf-8"))
    return value - 2**32 if value >= 2**31 else value


@contextmanager
def _one_processor_per_event(key: str):
    """Hold an advisory lock for the whole of one event's work.

    The row lock alone is not enough. ``_handle_charge`` commits the inflow before
    it attempts the split, and a commit releases row locks, so a second delivery
    could start the same work between those commits. This lock belongs to a
    connection rather than a transaction, so it survives those commits.

    It is taken on a connection of its own, not the request's: a Session returns its
    connection to the pool whenever a transaction ends, so a lock taken through it
    could be released on a different connection than the one holding it, which leaks
    the lock and blocks every later delivery of the same event. Holding the
    connection here for exactly as long as the lock is needed removes that doubt.

    Yields True when this delivery owns the event, False when another delivery owns
    it, and None when ownership could not be established at all, because the database
    refused or dropped the connection. None is not a decision about the event: the
    caller reports it as a transient failure so the provider delivers it again.
    """
    key_int = _event_lock_key(key)
    params = {"namespace": _ADVISORY_NAMESPACE, "key": key_int}
    connection: Connection | None = None
    acquired = False
    # Whether the lock statement was ever sent, and whether an answer came back.
    # They differ in one case that matters: the server can take the lock and the
    # client can lose the connection before reading the answer. ``acquired`` is false
    # there, but the session may well hold the lock, so the connection must not go
    # back to the pool as if nothing had happened.
    attempted = False
    confirmed = False
    try:
        try:
            connection = get_engine().connect()
            attempted = True
            acquired = bool(
                connection.execute(
                    sa.text("SELECT pg_try_advisory_lock(:namespace, :key)"), params
                ).scalar()
            )
            confirmed = True
        except Exception:  # noqa: BLE001 - reported to the caller as transient
            logger.exception(
                "could not take the advisory lock for webhook event %s", key
            )
            yield None
            return
        yield acquired
    finally:
        if connection is not None:
            if not attempted:
                # The statement was never sent, so the session cannot hold the lock.
                connection.close()
            else:
                released = False
                if confirmed and acquired:
                    try:
                        released = bool(
                            connection.execute(
                                sa.text("SELECT pg_advisory_unlock(:namespace, :key)"),
                                params,
                            ).scalar()
                        )
                        if not released:
                            logger.warning(
                                "PostgreSQL did not report the advisory lock for "
                                "webhook event %s as released",
                                key,
                            )
                    except Exception:  # noqa: BLE001 - the session is discarded
                        logger.exception(
                            "could not release the advisory lock for webhook event %s",
                            key,
                        )
                        released = False
                elif confirmed and not acquired:
                    # The server answered: this session does not hold the lock.
                    released = True
                else:
                    # The statement was sent and no answer came back, so whether this
                    # session holds the lock is unknown. It is discarded rather than
                    # risk handing a locked session to the next caller.
                    logger.warning(
                        "the advisory lock outcome for webhook event %s is unknown; "
                        "discarding the session that may hold it",
                        key,
                    )
                if not released:
                    # An advisory lock belongs to the session, not to the transaction
                    # or the Python object, so close() alone hands a locked session
                    # back to the pool. invalidate() ends the session, and PostgreSQL
                    # drops every lock it held.
                    connection.invalidate()
                connection.close()


def handle_paystack(session: Session, payload: dict) -> WebhookResult:
    event_type = str(payload.get("event") or "")
    data = payload.get("data") or {}

    if event_type not in SUPPORTED_PAYSTACK_EVENTS:
        return WebhookResult(
            status=WebhookStatus.IGNORED,
            duplicate=False,
            event_id=None,
            detail={"reason": f"unsupported event type: {event_type}"},
        )

    # The identity the payload fixes, used for the lock and for the failure log: an
    # attempt can fail before an event row exists to read the identity from.
    key = _event_key(event_type, data)

    # The lock is taken on that identity, and before any row of the event is touched.
    # Taken after the store it could not do its job: by then a duplicate delivery is
    # already queued behind the first one's row lock, waiting on a transaction it has
    # no influence over.
    with _one_processor_per_event(key) as mine:
        if mine is None:
            # Ownership could not be established, so nothing is known about this
            # event and nothing may be decided about it. The provider has to deliver
            # it again.
            return WebhookResult(
                status=WebhookStatus.FAILED,
                duplicate=False,
                event_id=None,
                detail={"reason": "the event lock could not be taken"},
                transient=True,
            )
        if not mine:
            # Another delivery of this same event is working right now. Nothing has
            # been written, so the provider must ask again rather than be told the
            # event is handled.
            return WebhookResult(
                status=WebhookStatus.FAILED,
                duplicate=True,
                event_id=None,
                detail={"reason": "another delivery is processing this event"},
                transient=True,
            )

        # Assigned by the store below. It stays None when the store itself fails, which
        # is why the handler must not read the event's identity from it.
        event: WebhookEvent | None = None
        try:
            # Storing and claiming are part of the attempt: a row that cannot be
            # claimed within the bound is an attempt that did not finish, not a
            # decision about the event.
            event, created = store_event(
                session,
                provider=PAYSTACK,
                event_type=event_type,
                payload=payload,
                signature_verified=True,
            )
            if not created:
                # Stored already. Finished work stays finished; an attempt that failed
                # is picked up again, which is how a delivery Paystack retries after a
                # transient failure gets its work done instead of being turned away as
                # a duplicate.
                stored = _claim_stored_event(session, event)
                if stored is None:
                    return WebhookResult(
                        status=WebhookStatus.IGNORED,
                        duplicate=True,
                        event_id=event.id,
                        detail={
                            "reason": "event already processed",
                            "event": event.provider_event_id,
                        },
                    )
                event = stored

            if event_type == "charge.success":
                detail = _handle_charge(session, data)
            else:
                detail = _handle_transfer(session, event_type, data)
        except Exception as exc:
            # Logged before anything else touches the session: once the transaction
            # is rolled back, this traceback is the only record of the original cause.
            logger.exception(
                "paystack webhook %s failed to process event %s",
                event_type,
                getattr(event, "provider_event_id", key),
            )
            return _record_processing_failure(
                session,
                provider=PAYSTACK,
                event_type=event_type,
                payload=payload,
                error=exc,
                transient=is_transient_database_error(exc),
            )

        event.status = (
            WebhookStatus.PROCESSED if detail.get("processed") else WebhookStatus.IGNORED
        )
        event.processed_at = datetime.now(UTC)
        # The reason an earlier attempt failed no longer describes the event.
        event.error = None
        session.flush()
        return WebhookResult(
            status=event.status,
            duplicate=not created,
            event_id=event.id,
            detail=detail,
        )


def _handle_charge(session: Session, data: dict) -> dict:
    """A salary landed in a collection account."""
    account = _resolve_collection_account(session, data)
    if account is None:
        return {"processed": False, "reason": "no collection account matches this payment"}

    raw_amount = data.get("amount")
    if raw_amount is None:
        raise ValidationError("charge event has no amount")
    # Paystack reports the amount in kobo (the subunit), which is the ledger's unit.
    amount_minor = int(raw_amount)
    if amount_minor <= 0:
        return {"processed": False, "reason": "amount is not positive"}

    reference = str(data.get("reference") or data.get("id"))
    inflow = collection_service.record_inflow(
        session,
        account=account,
        amount_minor=amount_minor,
        provider_reference=reference,
        paid_at=_parse_paid_at(data.get("paid_at")),
    )
    if not inflow.created:
        if inflow.cycle.status is not PayCycleStatus.PENDING:
            # A genuine duplicate: this salary period is booked and its split has
            # already been decided, so there is nothing left to do.
            return {
                "processed": False,
                "reason": "this salary period has already been recorded",
                "cycle_id": str(inflow.cycle.id),
            }
        # The inflow is booked but the cycle is still pending. That is what a failed
        # attempt leaves behind, and the retry of it is the delivery that has to
        # finish the split. Executing a cycle is idempotent, so this cannot book the
        # salary or reserve anything twice.
        cycle_id = inflow.cycle.id
        session.commit()
        return _execute_after_inflow(session, cycle_id, recovered=True)

    # Commit the inflow before attempting the split: the money is in, whatever
    # happens next. Execution then runs in its own transaction, and if it fails
    # the cycle stays pending for the scheduler.
    cycle_id = inflow.cycle.id
    session.commit()

    return _execute_after_inflow(session, cycle_id, recovered=False)


def _execute_after_inflow(session: Session, cycle_id: uuid.UUID, *, recovered: bool) -> dict:
    """Run the split for a booked inflow, in its own transaction."""
    try:
        report = execution_service.execute_cycle(session, cycle_id)
        session.commit()
    except Conflict:
        # Another worker owns this cycle at the moment. The salary is booked and
        # that worker will finish the split, so this delivery has nothing left to
        # do and must not be recorded as a failure of the payment.
        session.rollback()
        return {
            "processed": True,
            "cycle_id": str(cycle_id),
            "status": "executing",
            "recovered": recovered,
            "reason": "another worker is executing this cycle",
        }
    detail = {
        "processed": True,
        "cycle_id": str(cycle_id),
        "status": report.status.value,
        "distributed_minor": report.distributed_minor,
    }
    if recovered:
        detail["recovered"] = True
    return detail


def _handle_transfer(session: Session, event_type: str, data: dict) -> dict:
    reference = data.get("reference")
    if not reference:
        return {"processed": False, "reason": "transfer event has no reference"}
    outcome = {
        "transfer.success": TransferOutcome.SUCCESS,
        "transfer.failed": TransferOutcome.FAILED,
        "transfer.reversed": TransferOutcome.FAILED,
    }[event_type]
    try:
        transfer = transfer_service.settle_by_reference(
            session, str(reference), outcome, message=event_type
        )
    except NotFound:
        # Only a missing transfer is "not ours". Catching everything here reported a
        # deadlock or a constraint violation as an unknown reference, which marked
        # the event processed and discarded the reason it failed.
        return {"processed": False, "reason": "no matching transfer"}

    if transfer.pay_cycle_id is not None:
        # The cycle status is part of this webhook's job, so the cycle is locked
        # rather than claimed. `claim_cycle` uses SKIP LOCKED: when another worker
        # held the cycle it returned nothing and the status refresh was silently
        # dropped, leaving a settled payout on a cycle that still read "partial".
        cycle = transfer_service.lock_cycle(session, transfer.pay_cycle_id)
        if cycle is not None:
            execution_service.refresh_cycle_status(session, cycle)
    return {"processed": True, "transfer_id": str(transfer.id), "status": transfer.status.value}


def handle_dojah(session: Session, payload: dict) -> WebhookResult:
    """Liveness results. The outcome is only accepted from a signed callback."""
    data = payload.get("data") or {}
    event_type = str(payload.get("event") or "liveness")
    event, created = store_event(
        session,
        provider=DOJAH,
        event_type=event_type,
        payload=payload,
        signature_verified=True,
    )
    if not created:
        return WebhookResult(
            status=WebhookStatus.IGNORED,
            duplicate=True,
            event_id=event.id,
            detail={"reason": "event already processed"},
        )

    reference = data.get("reference")
    if not reference:
        event.status = WebhookStatus.IGNORED
        event.error = "no reference"
        session.flush()
        return WebhookResult(WebhookStatus.IGNORED, False, event.id, {"reason": "no reference"})

    status = str(data.get("status") or data.get("result") or "").lower()
    passed = status in {"success", "passed", "verified", "true", "completed"}
    attempt = kyc_service.complete_liveness(
        session, str(reference), passed=passed, reason=status or None
    )
    event.status = WebhookStatus.PROCESSED
    event.processed_at = datetime.now(UTC)
    session.flush()
    return WebhookResult(
        WebhookStatus.PROCESSED,
        False,
        event.id,
        {"processed": True, "verified": attempt.liveness_verified},
    )
