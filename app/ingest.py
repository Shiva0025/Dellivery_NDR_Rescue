"""NDR ingestion: the poller (source of truth) and the TMS webhook (a speed-up; it drops events).

The opener is sent the moment an NDR is ingested, which is how the 30-minute contact target is met.

Feed facts (sandbox, checked 2026-12-22): `GET /v1/ndr?status=open` is in insertion order, so new
NDRs are appended to the last page, and closed NDRs drop out (which shifts the pages). Walking all
2,000 NDRs takes 41 requests of a 30-per-minute budget, so:
- every `poll_interval_seconds`, read page 1 (for the total) and the last two pages: about 3 requests
- every `full_sweep_minutes`, and at start-up, walk every page (catches anything the tail missed)
Poller reads use the "background" priority, which always leaves room for interactive reads and writes.

Dedupe is on ndr_id: an NDR that already has a conversation is never contacted again. A webhook only
names the AWB to look at; the NDR itself is always re-read from the TMS with our own key, so a forged
webhook cannot inject a customer or an address.
"""

import hashlib
import hmac
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.agent.conversations import open_conversation, parse_time, upsert_ndr, upsert_tenant
from app.models import NDR, Conversation, TimelineEvent
from app.services import Services
from app.tms import TMSAuthError, TMSClient, TMSRejected, TMSUnavailable

log = logging.getLogger("ingest")

PAGE_SIZE = 50


@dataclass
class IngestStats:
    seen: int = 0
    contacted: int = 0
    known: int = 0
    too_old: int = 0
    opted_out: int = 0
    closed: int = 0
    errors: int = 0
    awbs_contacted: list[str] = field(default_factory=list)

    def add(self, other: "IngestStats") -> None:
        for name in ("seen", "contacted", "known", "too_old", "opted_out", "closed", "errors"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.awbs_contacted += other.awbs_contacted


def webhook_token(session_secret: str) -> str:
    """The secret path segment of our webhook URL, derived from SESSION_SECRET (no extra config)."""
    return hmac.new(session_secret.encode(), b"tms-webhook", hashlib.sha256).hexdigest()[:32]


def webhook_url(public_base_url: str, session_secret: str) -> str:
    return f"{public_base_url.rstrip('/')}/api/webhooks/tms/{webhook_token(session_secret)}"


async def ingest_event(svc: Services, api_key: str, tms: TMSClient, event: dict[str, Any], *, source: str,
                       now: datetime) -> IngestStats:
    """Store one NDR and contact the customer, unless it is known, closed, too old or opted out."""
    stats = IngestStats(seen=1)
    if not event.get("ndr_id") or not event.get("awb"):
        stats.errors += 1
        return stats
    if str(event.get("status") or "open").lower() != "open":
        stats.closed += 1
        return stats
    if parse_time(event.get("attempted_at")) < now - timedelta(hours=svc.settings.ingest_max_age_hours):
        stats.too_old += 1
        return stats

    async with svc.lock_for(f"ndr:{event['ndr_id']}"):
        async with svc.sessionmaker() as session:
            has_conv = (await session.execute(
                select(Conversation.id).where(Conversation.ndr_id == event["ndr_id"]).limit(1)
            )).first() is not None
            if has_conv:
                stats.known += 1
                return stats
            tenant = await upsert_tenant(session, api_key, now)
            is_new = await session.get(NDR, event["ndr_id"]) is None
            ndr = await upsert_ndr(session, event, tenant.id, now)
            if is_new:
                session.add(TimelineEvent(awb=ndr.awb, ndr_id=ndr.ndr_id, at=now, type="NDR_INGESTED", actor="system",
                                          payload={"source": source, "attempt_no": ndr.attempt_no}))
            conv, messages = await open_conversation(svc, session, tms, ndr, channel="webchat", now=now,
                                                     check_tms_opt_out=False)
            await session.commit()
            if messages:
                stats.contacted += 1
                stats.awbs_contacted.append(ndr.awb)
            else:
                stats.opted_out += 1
    return stats


async def ingest_events(svc: Services, api_key: str, events: list[dict[str, Any]], *, source: str,
                        known: set[str] | None = None) -> IngestStats:
    """Newest first: the freshest NDRs are closest to the 30-minute target.

    `known` (the poller's memory) holds NDRs that already have a conversation. They are skipped without
    a database query, so polling an unchanged feed never wakes a sleeping database.
    """
    tms = svc.tms_factory(api_key)
    total = IngestStats()
    unique = {e.get("ndr_id"): e for e in events if e.get("ndr_id")}
    ordered = sorted(unique.values(), key=lambda e: parse_time(e.get("attempted_at")), reverse=True)
    for event in ordered:
        if known is not None and event["ndr_id"] in known:
            total.add(IngestStats(seen=1, known=1))
            continue
        try:
            stats = await ingest_event(svc, api_key, tms, event, source=source, now=svc.clock())
        except Exception:  # one bad record must not stop the batch
            log.exception("could not ingest NDR %s", event.get("ndr_id"))
            total.errors += 1
            continue
        total.add(stats)
        if known is not None and (stats.known or stats.contacted or stats.opted_out):
            known.add(event["ndr_id"])  # it has a conversation now
    if total.contacted or total.opted_out:
        svc.wake_scheduler()  # new openers start the reminder clock
    return total


class Poller:
    """Tail poll every cycle, full sweep at start-up and every `full_sweep_minutes`."""

    def __init__(self, svc: Services, api_key: str):
        self.svc = svc
        self.api_key = api_key
        self.last_full_sweep: datetime | None = None
        self.known: set[str] = set()  # NDRs that have a conversation: skipped without a database query

    def _sweep_due(self, now: datetime) -> bool:
        return (self.last_full_sweep is None
                or now - self.last_full_sweep >= timedelta(minutes=self.svc.settings.full_sweep_minutes))

    async def run_once(self) -> IngestStats:
        now = self.svc.clock()
        tms = self.svc.tms_factory(self.api_key)
        if self._sweep_due(now):
            events = await tms.list_ndrs("open", priority="background")
            self.last_full_sweep = now
            source = "poll_sweep"
        else:
            events = await self._tail(tms)
            source = "poll_tail"
        stats = await ingest_events(self.svc, self.api_key, events, source=source, known=self.known)
        if stats.contacted or stats.errors:
            log.info("%s: %d seen, %d contacted, %d known, %d too old, %d opted out, %d errors", source, stats.seen,
                     stats.contacted, stats.known, stats.too_old, stats.opted_out, stats.errors)
        return stats

    async def _tail(self, tms: TMSClient) -> list[dict[str, Any]]:
        first = await tms.ndr_page("open", 1, PAGE_SIZE, priority="background")
        events = list(first.get("data") or [])
        last = max(1, math.ceil(int(first.get("total") or 0) / PAGE_SIZE))
        for page in sorted({last - 1, last} - {0, 1}):
            body = await tms.ndr_page("open", page, PAGE_SIZE, priority="background")
            events += body.get("data") or []
        return events


def awb_from_webhook(body: Any) -> str | None:
    """Find the AWB in a webhook body. The payload shape is not documented, so look in the usual places."""
    if not isinstance(body, dict):
        return None
    for candidate in (body, body.get("data"), body.get("ndr"), body.get("payload"), body.get("event")):
        if isinstance(candidate, dict):
            awb = candidate.get("awb")
            if isinstance(awb, str) and 0 < len(awb) <= 64:
                return awb.strip()
    return None


async def ingest_awb(svc: Services, api_key: str, awb: str, *, source: str) -> IngestStats:
    """A webhook said an NDR was created: read it back from the TMS (the source of truth) and ingest it.

    An AWB we already talk to is answered from our own database: registration runs at every start-up,
    so the TMS may deliver one event several times, and none of those copies should cost a TMS request.
    """
    async with svc.sessionmaker() as session:
        known = (await session.execute(
            select(Conversation.id).join(NDR, NDR.ndr_id == Conversation.ndr_id).where(NDR.awb == awb).limit(1)
        )).first()
    if known is not None:
        return IngestStats(seen=1, known=1)
    tms = svc.tms_factory(api_key)
    try:
        event = await tms.get_ndr_by_awb(awb)
    except (TMSUnavailable, TMSRejected, TMSAuthError) as exc:
        log.warning("webhook lookup failed (%s); the poller will pick it up", type(exc).__name__)
        return IngestStats(errors=1)
    if not event:
        return IngestStats()
    return await ingest_events(svc, api_key, [event], source=source)
