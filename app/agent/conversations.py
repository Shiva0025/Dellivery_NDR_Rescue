"""Start a conversation for an AWB and handle customer messages. Used by the eval API (and the web chat later)."""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import templates as tpl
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


def _parse_time(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _upsert_tenant(session: AsyncSession, api_key: str, now: datetime) -> Tenant:
    tid = tenant_id_for_key(api_key)
    tenant = await session.get(Tenant, tid)
    if tenant is None:
        tenant = Tenant(id=tid, name="tms-tenant", tms_api_key_enc=encrypt(api_key), created_at=now)
        session.add(tenant)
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
    ndr.attempted_at = _parse_time(event.get("attempted_at"))
    ndr.payment_mode = event.get("payment_mode") or "COD"
    ndr.cod_amount = int(event.get("cod_amount") or 0)
    ndr.customer_name = customer.get("name") or ""
    ndr.phone_enc = encrypt(phone) if phone else None
    ndr.phone_hash = keyed_hash(phone) if phone else ""
    ndr.preferred_language = customer.get("preferred_language")
    ndr.address = event.get("address") or {}
    ndr.items = event.get("items") or []
    ndr.tms_status = str(event.get("status") or "open")
    return ndr


def _store(session: AsyncSession, conv: Conversation, sender: str, texts: list[str], now: datetime) -> None:
    for i, text in enumerate(texts):
        session.add(Message(conversation_id=conv.id, sender=sender, text=text, text_masked=mask_pii(text),
                            created_at=now + timedelta(milliseconds=i)))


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

    async with svc.lock_for(f"ndr:{event['ndr_id']}"):
        now = svc.clock()
        async with svc.sessionmaker() as session:
            tenant = await _upsert_tenant(session, api_key, now)
            ndr = await upsert_ndr(session, event, tenant.id, now)
            await supersede_active(session, ndr.ndr_id, now)
            lang = ndr.preferred_language if ndr.preferred_language in tpl.LANGS else "en"
            conv = Conversation(ndr_id=ndr.ndr_id, language=lang, channel="eval", opened_at=now, state="OPENED",
                                state_data={})
            session.add(conv)
            await session.flush()

            if await _is_opted_out(session, tms, ndr, svc.settings.opt_out_scope):
                conv.state = "OPTED_OUT"
                messages: list[str] = []  # STOP means no more messages, not even an opener
            else:
                ctx = TurnContext(session=session, tms=tms, conv=conv, ndr=ndr, now=now, windows=svc.windows,
                                  llm=svc.llm, opt_out_scope=svc.settings.opt_out_scope)
                messages = await Turn(ctx).opener()
            _store(session, conv, "bot", messages, now)
            await session.commit()
            return conv.id, messages


async def _is_opted_out(session: AsyncSession, tms: TMSClient, ndr: NDR, scope: str) -> bool:
    if await session.get(OptOut, opt_out_subject(ndr, scope)) is not None:
        return True
    try:
        shipment = await tms.get_shipment(ndr.awb)
    except (TMSUnavailable, TMSRejected, TMSAuthError):
        return False
    return bool(shipment.get("opted_out"))


async def post_message(svc: Services, conversation_id: uuid.UUID, text: str) -> list[str]:
    async with svc.lock_for(str(conversation_id)):
        now = svc.clock()
        async with svc.sessionmaker() as session:
            conv = await session.get(Conversation, conversation_id)
            if conv is None:
                raise NotFound("unknown conversation")
            ndr = await session.get(NDR, conv.ndr_id)
            tenant = await session.get(Tenant, ndr.tenant_id) if ndr else None
            if ndr is None or tenant is None:
                raise NotFound("conversation has no shipment")
            tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc))
            _store(session, conv, "customer", [text], now)
            ctx = TurnContext(session=session, tms=tms, conv=conv, ndr=ndr, now=now, windows=svc.windows,
                              llm=svc.llm, opt_out_scope=svc.settings.opt_out_scope)
            replies = await Turn(ctx).handle(text)
            _store(session, conv, "bot", replies, now + timedelta(milliseconds=1))
            await session.commit()
            return replies
