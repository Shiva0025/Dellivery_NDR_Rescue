"""Open conversations and handle customer messages. Used by the eval API, the NDR poller and webhook
(app/ingest.py), the scheduler (app/jobs.py) and, from Day 4, the web chat.

Locks: a customer message takes the conversation lock, then the NDR lock. Starting a conversation
and every background job take the NDR lock (jobs take the conversation lock first, in the same
order). So no two writers ever work on one NDR's outbox row at the same time.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import templates as tpl
from app.agent.brand import DEFAULT_RULES, load_rules
from app.agent.engine import Turn, TurnContext, opt_out_subject, supersede_active
from app.logging_setup import mask_pii
from app.models import NDR, Conversation, Message, OptOut, Tenant
from app.security import decrypt, encrypt, keyed_hash, tenant_id_for_key
from app.services import Services
from app.tms import TMSAuthError, TMSClient, TMSRejected, TMSUnavailable

log = logging.getLogger("agent.conversations")


class ConversationError(Exception):
    status = 400


class NotFound(ConversationError):
    status = 404


class Unauthorized(ConversationError):
    status = 401


class Upstream(ConversationError):
    status = 503


def parse_time(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def upsert_tenant(session: AsyncSession, api_key: str, now: datetime) -> Tenant:
    tid = tenant_id_for_key(api_key)
    tenant = await session.get(Tenant, tid)
    if tenant is None:
        # Insert if absent: conversations started at the same moment with a key we have not seen would all
        # insert this row, and the losers failed on the primary key (found by the local load test). Here
        # the others wait for the first insert and then read its row. The row is written straight away, as
        # the models declare no relationship() and child rows must not be flushed before their parent.
        dialect = (await session.connection()).dialect.name
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        await session.execute(insert(Tenant).values(
            id=tid, name="tms-tenant", tms_api_key_enc=encrypt(api_key), created_at=now,
        ).on_conflict_do_nothing(index_elements=["id"]))
        tenant = await session.get(Tenant, tid)
    return tenant


async def upsert_ndr(session: AsyncSession, event: dict[str, Any], tenant_id: str, now: datetime) -> NDR:
    customer = event.get("customer") or {}
    phone = str(customer.get("phone") or "")
    ndr = await session.get(NDR, event["ndr_id"])
    if ndr is None:
        ndr = NDR(ndr_id=event["ndr_id"], ingested_at=now)
        session.add(ndr)
    ndr.awb = event["awb"]
    ndr.tenant_id = tenant_id
    ndr.brand = event.get("brand") or ""
    ndr.reason_code = event.get("reason_code") or ""
    ndr.courier_remark = event.get("courier_remark") or ""
    ndr.attempt_no = int(event.get("attempt_no") or 1)
    ndr.attempted_at = parse_time(event.get("attempted_at"))
    ndr.payment_mode = event.get("payment_mode") or "COD"
    ndr.cod_amount = int(event.get("cod_amount") or 0)
    ndr.customer_name = customer.get("name") or ""
    ndr.phone_enc = encrypt(phone) if phone else None
    ndr.phone_hash = keyed_hash(phone) if phone else ""
    ndr.preferred_language = customer.get("preferred_language")
    ndr.address = event.get("address") or {}
    ndr.items = event.get("items") or []
    ndr.tms_status = str(event.get("status") or "open")
    await session.flush()  # the NDR row must exist before a conversation or event points at it
    return ndr


def store_messages(session: AsyncSession, conv: Conversation, sender: str, texts: list[str], now: datetime) -> None:
    """Save messages and remember who spoke last (the reminder scheduler reads last_bot_at/last_customer_at)."""
    for i, text in enumerate(texts):
        session.add(Message(conversation_id=conv.id, sender=sender, text=text, text_masked=mask_pii(text),
                            created_at=now + timedelta(milliseconds=i)))
    if texts and sender == "customer":
        conv.last_customer_at = now
    elif texts and sender in ("bot", "agent"):
        conv.last_bot_at = now + timedelta(milliseconds=len(texts) - 1)


async def turn_context(svc: Services, session: AsyncSession, tms: TMSClient, conv: Conversation, ndr: NDR,
                       now: datetime) -> TurnContext:
    # Eval API conversations always use the default brand rules: the console's demo logins are public,
    # and a changed setting must not change how the evaluator's conversations behave.
    rules = DEFAULT_RULES if conv.channel == "eval" else await load_rules(session, ndr.brand)
    return TurnContext(session=session, tms=tms, conv=conv, ndr=ndr, now=now, windows=svc.windows, llm=svc.llm,
                       opt_out_scope=svc.settings.opt_out_scope, brand=rules)


async def is_locally_opted_out(session: AsyncSession, ndr: NDR, scope: str) -> bool:
    return await session.get(OptOut, opt_out_subject(ndr, scope)) is not None


async def open_conversation(svc: Services, session: AsyncSession, tms: TMSClient, ndr: NDR, *, channel: str,
                            now: datetime, tms_opted_out: bool = False) -> tuple[Conversation, list[str]]:
    """Create a conversation and send the opener, unless the customer has opted out (then: silence).

    The caller holds the NDR lock. `tms_opted_out` is the TMS `opted_out` flag, read by the caller
    before it opened the database session (a TMS read can wait a minute or more for a rate-limit slot,
    and must not hold a database connection meanwhile). The poller skips that read when ingesting a
    2,000-NDR backlog and relies on the local opt-out list, which holds every STOP this service has received.
    """
    lang = ndr.preferred_language if ndr.preferred_language in tpl.LANGS else "en"
    conv = Conversation(ndr_id=ndr.ndr_id, language=lang, channel=channel, opened_at=now, state="OPENED",
                        state_data={})
    session.add(conv)
    await session.flush()
    opted_out = tms_opted_out or await is_locally_opted_out(session, ndr, svc.settings.opt_out_scope)
    if opted_out:
        conv.state, conv.resolved_at = "OPTED_OUT", now
        return conv, []  # STOP means no more messages, not even an opener
    messages = await Turn(await turn_context(svc, session, tms, conv, ndr, now)).opener()
    store_messages(session, conv, "bot", messages, now)
    return conv, messages


async def start_conversation(svc: Services, awb: str, api_key: str) -> tuple[uuid.UUID, list[str]]:
    tms = svc.tms_factory(api_key)
    try:
        event = await tms.get_ndr_by_awb(awb)
    except TMSAuthError as exc:
        raise Unauthorized("the TMS rejected this API key") from exc
    except (TMSUnavailable, TMSRejected) as exc:
        raise Upstream("the TMS is not reachable right now") from exc
    if not event:
        raise NotFound("no NDR found for this AWB")
    tms_opted_out = await _tms_opted_out(tms, str(event["awb"]))  # before the session: see open_conversation

    async with svc.lock_for(f"ndr:{event['ndr_id']}"):
        now = svc.clock()
        async with svc.sessionmaker() as session:
            tenant = await upsert_tenant(session, api_key, now)
            ndr = await upsert_ndr(session, event, tenant.id, now)
            await supersede_active(session, ndr.ndr_id, now)
            conv, messages = await open_conversation(svc, session, tms, ndr, channel="eval", now=now,
                                                     tms_opted_out=tms_opted_out)
            await session.commit()
            return conv.id, messages


async def _tms_opted_out(tms: TMSClient, awb: str) -> bool:
    try:
        shipment = await tms.get_shipment(awb)
    except (TMSUnavailable, TMSRejected, TMSAuthError):
        return False
    return bool(shipment.get("opted_out"))


async def _ndr_id_of(svc: Services, conversation_id: uuid.UUID) -> str:
    async with svc.sessionmaker() as session:
        conv = await session.get(Conversation, conversation_id)
        if conv is None:
            raise NotFound("unknown conversation")
        return conv.ndr_id


async def post_message(svc: Services, conversation_id: uuid.UUID, text: str) -> list[str]:
    ndr_id = await _ndr_id_of(svc, conversation_id)
    async with svc.lock_for(str(conversation_id)), svc.lock_for(f"ndr:{ndr_id}"):
        now = svc.clock()
        async with svc.sessionmaker() as session:
            conv = await session.get(Conversation, conversation_id)
            ndr = await session.get(NDR, conv.ndr_id) if conv else None
            tenant = await session.get(Tenant, ndr.tenant_id) if ndr else None
            if conv is None or ndr is None or tenant is None:
                raise NotFound("conversation has no shipment")
            tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc))
            store_messages(session, conv, "customer", [text], now)
            replies = await Turn(await turn_context(svc, session, tms, conv, ndr, now)).handle(text)
            store_messages(session, conv, "bot", replies, now + timedelta(milliseconds=1))
            await session.commit()
            return replies
