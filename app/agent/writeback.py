"""Exactly-once write-back to the TMS through the outbox table (ARCHITECTURE.md section 3).

1. Before calling the TMS, a PENDING outbox row is committed. Its idempotency key is fixed:
   ndr:{ndr_id}:{action}:v{version}. Every retry, from any request or process, sends the same key.
2. The TMS client retries 5xx, 429 and network errors with that key. The sandbox replays the first
   response for a repeated key, so a lost acknowledgement cannot become a second booking.
3. If every attempt fails and the request may have been applied (`maybe_committed`), we read the
   shipment back. If the TMS already shows the outcome, the row is DONE.
4. A 4xx rejection (BAD_DATE, NOT_SERVICEABLE...) marks the row FAILED_PERMANENT. Only then may a
   new payload be written, under a new key version.
5. One outcome per NDR: a different outcome after DONE is a CONFLICT and goes to a human.
6. A row still PENDING after the interactive retries is retried by the background worker
   (app/jobs.py) with the same key, backing off 1, 2, 4, 8 then every 15 minutes. A new row carries
   a short lease (next_try_at = now + LEASE) so the worker never races the request that is still
   sending it.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NDR, OutboxWrite, TimelineEvent
from app.tms import TMSAuthError, TMSClient, TMSRejected, TMSUnavailable, idempotency_key

log = logging.getLogger("agent.writeback")

Status = Literal["done", "pending", "rejected", "conflict"]

LEASE = timedelta(minutes=2)
MAX_BACKOFF_MINUTES = 15


def retry_delay(attempts: int) -> timedelta:
    """Delay before the background worker tries a parked write again (attempts already made >= 1)."""
    return timedelta(minutes=min(2 ** max(attempts - 1, 0), MAX_BACKOFF_MINUTES))


@dataclass
class WriteOutcome:
    status: Status
    data: dict[str, Any] | None = None
    code: str | None = None
    message: str | None = None
    replayed: bool = False


def kind_for(action: str) -> str:
    return "optout" if action == "opt_out" else "outcome"


async def _call(tms: TMSClient, awb: str, action: str, payload: dict[str, Any], key: str):
    if action == "reattempt":
        return await tms.schedule_reattempt(awb, payload["date"], payload["slot"], payload.get("note", ""), key=key)
    if action == "address":
        return await tms.update_address(awb, line1=payload["line1"], landmark=payload.get("landmark") or "",
                                        city=payload.get("city") or "", pincode=payload["pincode"], key=key)
    if action == "prepaid":
        return await tms.switch_to_prepaid(awb, key=key)
    if action == "rto":
        return await tms.confirm_rto(awb, payload.get("reason", "customer_refused"), key=key)
    if action == "opt_out":
        return await tms.opt_out(awb, key=key)
    raise ValueError(f"unknown action {action}")


def shipment_shows(action: str, payload: dict[str, Any], shipment: dict[str, Any]) -> bool:
    """Does the TMS shipment already reflect this write? Used to reconcile a lost acknowledgement."""
    if action == "reattempt":
        nxt = shipment.get("next_attempt") or {}
        return nxt.get("date") == payload["date"] and nxt.get("slot") == payload["slot"]
    if action == "address":
        addr = shipment.get("address") or {}
        return str(addr.get("pincode")) == payload["pincode"] and addr.get("line1") == payload["line1"]
    if action == "prepaid":
        return str(shipment.get("payment_mode", "")).upper().startswith("PREPAID")
    if action == "rto":
        return str(shipment.get("status", "")).upper() == "RTO_CONFIRMED"
    if action == "opt_out":
        return bool(shipment.get("opted_out"))
    return False


async def _event(session: AsyncSession, ndr: NDR, type_: str, payload: dict[str, Any], now: datetime,
                 actor: str = "bot") -> None:
    session.add(TimelineEvent(awb=ndr.awb, ndr_id=ndr.ndr_id, at=now, type=type_, actor=actor, payload=payload))


async def perform_write(
    session: AsyncSession, tms: TMSClient, ndr: NDR, action: str, payload: dict[str, Any], now: datetime,
    actor: str = "bot",
) -> WriteOutcome:
    """`actor` is who asked for the write, as shown in the timeline: bot, or agent:<email> from the console."""
    kind = kind_for(action)
    row = (await session.execute(
        select(OutboxWrite).where(OutboxWrite.ndr_id == ndr.ndr_id, OutboxWrite.kind == kind)
    )).scalar_one_or_none()

    if row is not None and row.status == "DONE":
        if row.action == action and row.payload == payload:
            return WriteOutcome("done", data=row.tms_response, replayed=True)  # a repeated "yes"
        return WriteOutcome("conflict", data=row.tms_response, code="ALREADY_DONE")

    if row is not None and row.status == "PENDING" and (row.action != action or row.payload != payload):
        # An earlier write is unresolved. Only replace it if the TMS shows it never landed.
        try:
            shipment = await tms.get_shipment(ndr.awb)
        except (TMSUnavailable, TMSRejected, TMSAuthError):
            return WriteOutcome("pending", code="EARLIER_WRITE_UNRESOLVED")
        if shipment_shows(row.action, row.payload, shipment):
            row.status, row.tms_response = "DONE", shipment
            await session.commit()
            return WriteOutcome("conflict", data=shipment, code="ALREADY_DONE")
        row.status = "FAILED_PERMANENT"  # never landed: safe to supersede under a new key version

    if row is None:
        row = OutboxWrite(ndr_id=ndr.ndr_id, kind=kind, action=action, payload=payload, version=1,
                          idempotency_key=idempotency_key(ndr.ndr_id, action, 1), status="PENDING",
                          attempts=0, next_try_at=now + LEASE, created_at=now)
        session.add(row)
    elif row.status == "FAILED_PERMANENT":
        row.version += 1
        row.action, row.payload = action, payload
        row.idempotency_key = idempotency_key(ndr.ndr_id, action, row.version)
        row.status, row.last_error, row.attempts = "PENDING", None, 0
        row.next_try_at = now + LEASE
    await session.commit()  # the intent is durable before the TMS sees anything

    row.attempts += 1
    try:
        result = await _call(tms, ndr.awb, action, payload, row.idempotency_key)
    except TMSRejected as exc:
        row.status, row.last_error = "FAILED_PERMANENT", f"{exc.code}: {exc.message}"
        await _event(session, ndr, "TMS_WRITE_REJECTED", {"action": action, "code": exc.code}, now, actor)
        await session.commit()
        return WriteOutcome("rejected", code=exc.code, message=exc.message)
    except TMSAuthError:
        row.status, row.last_error = "FAILED_PERMANENT", "UNAUTHORIZED"
        await _event(session, ndr, "TMS_WRITE_REJECTED", {"action": action, "code": "UNAUTHORIZED"}, now, actor)
        await session.commit()
        return WriteOutcome("rejected", code="UNAUTHORIZED")
    except TMSUnavailable as exc:
        row.last_error = str(exc)
        if exc.maybe_committed:
            try:
                shipment = await tms.get_shipment(ndr.awb)
            except (TMSUnavailable, TMSRejected, TMSAuthError):
                shipment = None
            if shipment is not None and shipment_shows(action, payload, shipment):
                row.status, row.tms_response = "DONE", shipment
                await _event(session, ndr, "TMS_WRITE_DONE", {"action": action, "reconciled": True}, now, actor)
                await session.commit()
                return WriteOutcome("done", data=shipment)
        row.next_try_at = now + retry_delay(row.attempts)
        await _event(session, ndr, "TMS_WRITE_PENDING", {"action": action}, now, actor)
        await session.commit()
        log.warning("write %s for %s still pending after retries", action, ndr.ndr_id)
        return WriteOutcome("pending", code="TMS_UNAVAILABLE")

    row.status, row.tms_response = "DONE", result.data
    await _event(session, ndr, "TMS_WRITE_DONE", {"action": action, "replayed": result.replayed}, now, actor)
    await session.commit()
    return WriteOutcome("done", data=result.data, replayed=result.replayed)
