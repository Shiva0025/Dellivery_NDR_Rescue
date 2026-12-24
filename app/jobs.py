"""Background jobs, run inside the web process (one Render instance, see ARCHITECTURE.md section 8).

- reminders: one reminder when the customer has been silent `reminder_after_minutes` while the bot
  waits on them. The local opt-out list is checked first, as before every outbound message.
- no-reply handoff: still silent `handoff_after_reminder_minutes` after the reminder (or after any
  later bot message), the conversation goes to the ops queue. Nothing is written: silence is not consent.
- outbox retries: a TMS write that was still pending when the customer was answered is retried with
  the same idempotency key until it lands (or is rejected), and the customer then gets the result.
- the NDR poller (app/ingest.py), and one webhook registration at start-up.
- keep-warm: a GET to the app's own public /livez, so Render's free plan does not spin it down.

Each job selects candidate ids first, then re-checks every candidate under its locks in a fresh
session, so a customer message arriving at the same moment always wins.
"""

import asyncio
import contextlib
import logging
import uuid
from datetime import datetime, timedelta

import httpx
from sqlalchemy import and_, func, or_, select

from app.agent.conversations import is_locally_opted_out, store_messages, turn_context
from app.agent.engine import WAITING_STATES, Turn
from app.agent.writeback import perform_write
from app.ingest import Poller, webhook_url
from app.models import NDR, Conversation, OutboxWrite, Tenant
from app.security import decrypt
from app.services import Services
from app.tms import TMSAuthError, TMSRejected, TMSUnavailable

log = logging.getLogger("jobs")

BATCH = 200
WEBHOOK_RETRY = timedelta(minutes=10)
# With nothing due and no activity, the scheduler still looks once an hour (a safety net). Each look
# wakes a sleeping Neon compute for its 5-minute timeout: about 15 CU-hours a month at 0.25 CU.
IDLE_RECHECK = timedelta(minutes=60)


def _waiting_on_customer():
    """The bot asked something, spoke last, and the customer has not answered since."""
    return and_(
        Conversation.state.in_(WAITING_STATES),
        Conversation.controller == "bot",
        Conversation.last_bot_at.is_not(None),
        or_(Conversation.last_customer_at.is_(None), Conversation.last_customer_at < Conversation.last_bot_at),
    )


def _silent_since(cutoff: datetime):
    """Waiting on the customer since before `cutoff`."""
    return and_(_waiting_on_customer(), Conversation.last_bot_at <= cutoff)


async def _candidates(svc: Services, *conditions) -> list[tuple[uuid.UUID, str]]:
    async with svc.sessionmaker() as session:
        rows = await session.execute(select(Conversation.id, Conversation.ndr_id).where(*conditions)
                                     .order_by(Conversation.last_bot_at).limit(BATCH))
        return [(r[0], r[1]) for r in rows]


async def _nudge(svc: Services, conv_id: uuid.UUID, ndr_id: str, kind: str) -> bool:
    """Send the reminder (kind="reminder") or hand off (kind="handoff") if it is still due."""
    s = svc.settings
    async with svc.lock_for(str(conv_id)), svc.lock_for(f"ndr:{ndr_id}"):
        now = svc.clock()
        async with svc.sessionmaker() as session:
            conv = await session.get(Conversation, conv_id)
            ndr = await session.get(NDR, ndr_id)
            tenant = await session.get(Tenant, ndr.tenant_id) if ndr else None
            if conv is None or ndr is None or tenant is None:
                return False
            if kind == "reminder":
                due = conv.reminder_at is None and _is_silent(conv, now - timedelta(minutes=s.reminder_after_minutes))
            else:
                due = conv.reminder_at is not None and _is_silent(
                    conv, now - timedelta(minutes=s.handoff_after_reminder_minutes))
            if not due:
                return False
            if await is_locally_opted_out(session, ndr, s.opt_out_scope):
                conv.state, conv.resolved_at = "OPTED_OUT", now  # a STOP elsewhere: never message again
                await session.commit()
                return False
            tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc))
            turn = Turn(await turn_context(svc, session, tms, conv, ndr, now))
            messages = turn.reminder() if kind == "reminder" else turn.no_reply_handoff()
            store_messages(session, conv, "bot", messages, now)
            await session.commit()
            return True


def _is_silent(conv: Conversation, cutoff: datetime) -> bool:
    return (conv.state in WAITING_STATES and conv.controller == "bot" and conv.last_bot_at is not None
            and conv.last_bot_at <= cutoff
            and (conv.last_customer_at is None or conv.last_customer_at < conv.last_bot_at))


async def send_due_reminders(svc: Services) -> int:
    cutoff = svc.clock() - timedelta(minutes=svc.settings.reminder_after_minutes)
    sent = 0
    for conv_id, ndr_id in await _candidates(svc, _silent_since(cutoff), Conversation.reminder_at.is_(None)):
        sent += await _nudge(svc, conv_id, ndr_id, "reminder")
    return sent


async def hand_off_silent(svc: Services) -> int:
    cutoff = svc.clock() - timedelta(minutes=svc.settings.handoff_after_reminder_minutes)
    done = 0
    for conv_id, ndr_id in await _candidates(svc, _silent_since(cutoff), Conversation.reminder_at.is_not(None)):
        done += await _nudge(svc, conv_id, ndr_id, "handoff")
    return done


async def retry_due_writes(svc: Services) -> int:
    """Retry parked outbox rows. Returns how many reached the TMS (done) in this pass."""
    now = svc.clock()
    async with svc.sessionmaker() as session:
        due = (await session.execute(
            select(OutboxWrite.id, OutboxWrite.ndr_id)
            .where(OutboxWrite.status == "PENDING", OutboxWrite.next_try_at <= now)
            .order_by(OutboxWrite.next_try_at).limit(BATCH)
        )).all()
        latest = {}
        for _, ndr_id in due:
            conv_id = (await session.execute(
                select(Conversation.id).where(Conversation.ndr_id == ndr_id)
                .order_by(Conversation.opened_at.desc()).limit(1)
            )).scalar_one_or_none()
            latest[ndr_id] = conv_id
    landed = 0
    for row_id, ndr_id in due:
        try:
            landed += await _retry_one(svc, row_id, ndr_id, latest.get(ndr_id))
        except Exception:
            log.exception("outbox retry failed for %s", ndr_id)
    return landed


async def _retry_one(svc: Services, row_id: uuid.UUID, ndr_id: str, conv_id: uuid.UUID | None) -> bool:
    conv_lock = svc.lock_for(str(conv_id)) if conv_id else contextlib.nullcontext()
    async with conv_lock, svc.lock_for(f"ndr:{ndr_id}"):
        now = svc.clock()
        async with svc.sessionmaker() as session:
            row = await session.get(OutboxWrite, row_id)
            ndr = await session.get(NDR, ndr_id)
            tenant = await session.get(Tenant, ndr.tenant_id) if ndr else None
            if row is None or row.status != "PENDING" or row.next_try_at > now or ndr is None or tenant is None:
                return False
            tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc))
            conv = await session.get(Conversation, conv_id) if conv_id else None
            if row.kind == "outcome" and conv is not None and conv.state == "WRITE_PENDING":
                # The customer is told the result in the same conversation.
                messages = await Turn(await turn_context(svc, session, tms, conv, ndr, now)).retry_write()
                store_messages(session, conv, "bot", messages, now)
                await session.commit()
            else:
                # An opt-out (never message again) or a conversation that has moved on: just land the write.
                await perform_write(session, tms, ndr, row.action, row.payload or {}, now)
            await session.refresh(row)
            return row.status == "DONE"


async def register_webhook(svc: Services) -> bool:
    s = svc.settings
    if not (s.tms_api_key and s.public_base_url and s.webhook_register):
        return False
    try:
        await svc.tms_factory(s.tms_api_key).register_webhook(webhook_url(s.public_base_url, s.session_secret))
    except (TMSUnavailable, TMSRejected, TMSAuthError) as exc:
        log.warning("webhook registration failed (%s); polling still covers every NDR", type(exc).__name__)
        return False
    log.info("webhook registered for ndr.created")
    return True


async def next_due(svc: Services) -> datetime | None:
    """The earliest moment a parked write, a reminder or a no-reply handoff can become due."""
    s = svc.settings
    async with svc.sessionmaker() as session:
        write = (await session.execute(
            select(func.min(OutboxWrite.next_try_at)).where(OutboxWrite.status == "PENDING"))).scalar()
        remind = (await session.execute(select(func.min(Conversation.last_bot_at)).where(
            _waiting_on_customer(), Conversation.reminder_at.is_(None)))).scalar()
        hand = (await session.execute(select(func.min(Conversation.last_bot_at)).where(
            _waiting_on_customer(), Conversation.reminder_at.is_not(None)))).scalar()
    times = [write] if write else []
    if remind:
        times.append(remind + timedelta(minutes=s.reminder_after_minutes))
    if hand:
        times.append(hand + timedelta(minutes=s.handoff_after_reminder_minutes))
    return min(times) if times else None


async def scheduler_pass(svc: Services) -> dict[str, int]:
    """Run the jobs, unless nothing can be due yet: then the database is not touched at all."""
    if svc.scheduler_due_at is not None and svc.clock() < svc.scheduler_due_at:
        return {"writes_landed": 0, "reminders": 0, "handoffs": 0}
    seq = svc.activity_seq
    result = {
        "writes_landed": await retry_due_writes(svc),
        "reminders": await send_due_reminders(svc),
        "handoffs": await hand_off_silent(svc),
    }
    due, recheck = await next_due(svc), svc.clock() + IDLE_RECHECK
    # Something happened during this pass (a request finished, an NDR was ingested): look again next tick.
    svc.scheduler_due_at = (min(due, recheck) if due else recheck) if svc.activity_seq == seq else None
    return result


async def keep_warm_ping(svc: Services, http: httpx.AsyncClient | None = None) -> bool:
    """GET this service's own public /livez. The request leaves the instance and comes back in through
    Render's router like any visitor's, which is what Render counts as inbound traffic (a request to
    localhost would not be). /livez sends no SQL, so the database can still sleep."""
    url = svc.settings.public_base_url.rstrip("/") + "/livez"
    try:
        if http is None:
            async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "dellivery-ndr-rescue keep-warm"}) as c:
                r = await c.get(url)
        else:
            r = await http.get(url)
    except httpx.HTTPError as exc:
        log.warning("keep-warm ping failed: %s", type(exc).__name__)
        return False
    if r.status_code != 200:
        log.warning("keep-warm ping got HTTP %s", r.status_code)
        return False
    return True


async def _nothing() -> None:
    return None


class BackgroundWorker:
    """Up to three loops: the scheduler (every `scheduler_interval_seconds`), the poller (every
    `poll_interval_seconds`, only when TMS_API_KEY is set) and keep-warm (every `keep_warm_minutes`,
    only when it is set and the public URL is known). Errors are logged and the loop goes on."""

    def __init__(self, svc: Services):
        self.svc = svc
        self.tasks: list[asyncio.Task] = []
        self.poller = Poller(svc, svc.settings.tms_api_key) if svc.settings.tms_api_key else None
        # Registration is retried until it works: a TMS or DNS outage at boot must not leave the deploy
        # on polling alone until the next restart. None = registered, or not configured.
        self.webhook_retry_at: datetime | None = svc.clock()
        self.keep_warm_http: httpx.AsyncClient | None = None  # tests pass a mock transport here

    def start(self) -> None:
        s = self.svc.settings
        self.tasks.append(asyncio.create_task(self._loop("scheduler", s.scheduler_interval_seconds,
                                                         self._scheduler_tick), name="scheduler"))
        if self.poller is not None:
            self.tasks.append(asyncio.create_task(self._loop("poller", s.poll_interval_seconds,
                                                             self._poll_tick, first=self._first_poll), name="poller"))
        if s.keep_warm_minutes > 0 and s.public_base_url:
            # The first ping waits one interval: at start-up the instance is not behind the router yet.
            self.tasks.append(asyncio.create_task(self._loop("keep-warm", s.keep_warm_minutes * 60,
                                                             self._keep_warm_tick, first=_nothing), name="keep-warm"))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _scheduler_tick(self) -> None:
        result = await scheduler_pass(self.svc)
        if any(result.values()):
            log.info("scheduler: %s", result)

    async def _keep_warm_tick(self) -> None:
        await keep_warm_ping(self.svc, self.keep_warm_http)

    async def _first_poll(self) -> None:
        await self._poll_tick()

    async def _poll_tick(self) -> None:
        assert self.poller is not None
        await self._register_webhook_if_due()
        await self.poller.run_once()

    async def _register_webhook_if_due(self) -> None:
        now = self.svc.clock()
        if self.webhook_retry_at is None or now < self.webhook_retry_at:
            return
        s = self.svc.settings
        if not (s.tms_api_key and s.public_base_url and s.webhook_register) or await register_webhook(self.svc):
            self.webhook_retry_at = None
        else:
            self.webhook_retry_at = now + WEBHOOK_RETRY

    async def _loop(self, name: str, interval: int, tick, first=None) -> None:
        step = first or tick
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s tick failed", name)
            step = tick
            await asyncio.sleep(max(interval, 1))
