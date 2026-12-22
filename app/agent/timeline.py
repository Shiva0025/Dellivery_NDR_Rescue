"""One chronological timeline per shipment: our own events (append-only) merged with the TMS timeline[].

Our events say what the agent did and why (CONTACTED, REMINDER_SENT, OUTCOME_CONFIRMED,
TMS_WRITE_DONE, HANDED_OFF...). The TMS events say what the shipment record shows
(DELIVERY_FAILED, REATTEMPT_SCHEDULED...). Together they show that a confirmation became exactly
one TMS change. The TMS part is best effort: if the TMS is down, our events are still returned.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.conversations import parse_time
from app.models import NDR, TimelineEvent
from app.tms import TMSAuthError, TMSClient, TMSRejected, TMSUnavailable


async def merged_timeline(session: AsyncSession, tms: TMSClient | None, ndr: NDR) -> dict[str, Any]:
    rows = (await session.execute(
        select(TimelineEvent).where(TimelineEvent.ndr_id == ndr.ndr_id).order_by(TimelineEvent.at, TimelineEvent.id)
    )).scalars().all()
    items: list[dict[str, Any]] = [
        {"at": r.at, "source": "app", "type": r.type, "actor": r.actor, "detail": r.payload or {}} for r in rows
    ]
    tms_error = None
    if tms is not None:
        try:
            shipment = await tms.get_shipment(ndr.awb)
            for e in shipment.get("timeline") or []:
                items.append({"at": parse_time(e.get("at")), "source": "tms", "type": str(e.get("event")),
                              "actor": "tms", "detail": {"detail": e.get("detail")} if e.get("detail") else {}})
        except (TMSUnavailable, TMSRejected, TMSAuthError) as exc:
            tms_error = type(exc).__name__
    order = {"tms": 0, "app": 1}  # same instant: the TMS record first (e.g. DELIVERY_FAILED before CONTACTED)
    items.sort(key=lambda i: (i["at"] or datetime.min.replace(tzinfo=UTC), order[i["source"]]))
    for i in items:
        i["at"] = i["at"].astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {"events": items, "tms_error": tms_error}
