"""The evaluation API. Paths and JSON shapes are fixed by the problem statement; do not rename them.

POST /api/eval/conversations                 {"awb", "tms_api_key"} -> {"conversation_id", "messages": [{"text"}]}
POST /api/eval/conversations/{id}/messages   {"text"}               -> {"messages": [{"text"}]}

Enabled only when EVAL_ENDPOINTS_ENABLED=true (404 otherwise). A reply is returned only after any
TMS write-back for that turn has finished (or been parked in the outbox after retries).

GET /api/eval/conversations/{id} is an extra, read-only view (it changes nothing in the two required
endpoints): the full transcript, including a reminder sent while the customer was silent, the
state, the merged timeline and the LLM cost.
"""

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.agent.conversations import ConversationError, post_message, start_conversation
from app.agent.timeline import merged_timeline
from app.models import NDR, Conversation, LLMCall, Message, Tenant
from app.security import decrypt
from app.services import Services, build_services

router = APIRouter(prefix="/api/eval", tags=["eval"])


class StartRequest(BaseModel):
    awb: str = Field(min_length=1, max_length=64)
    tms_api_key: str = Field(min_length=1, max_length=256)


class MessageRequest(BaseModel):
    text: str = Field(max_length=4000)


class OutMessage(BaseModel):
    text: str


class StartResponse(BaseModel):
    conversation_id: str
    messages: list[OutMessage]


class MessagesResponse(BaseModel):
    messages: list[OutMessage]


def get_services(request: Request) -> Services:
    svc = getattr(request.app.state, "services", None)
    if svc is None:
        from app.config import get_settings

        svc = request.app.state.services = build_services(get_settings())
    return svc


def _require_enabled(svc: Services) -> None:
    if not svc.settings.eval_endpoints_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


@router.post("/conversations", response_model=StartResponse)
async def create_conversation(body: StartRequest, request: Request) -> StartResponse:
    svc = get_services(request)
    _require_enabled(svc)
    try:
        conv_id, texts = await start_conversation(svc, body.awb.strip(), body.tms_api_key.strip())
    except ConversationError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return StartResponse(conversation_id=str(conv_id), messages=[OutMessage(text=t) for t in texts])


@router.post("/conversations/{conversation_id}/messages", response_model=MessagesResponse)
async def send_message(conversation_id: str, body: MessageRequest, request: Request) -> MessagesResponse:
    svc = get_services(request)
    _require_enabled(svc)
    try:
        conv_uuid = uuid.UUID(conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="unknown conversation") from exc
    try:
        texts = await post_message(svc, conv_uuid, body.text)
    except ConversationError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return MessagesResponse(messages=[OutMessage(text=t) for t in texts])


class TranscriptMessage(BaseModel):
    sender: str
    text: str
    at: str


class ConversationView(BaseModel):
    conversation_id: str
    awb: str
    state: str
    controller: str
    channel: str
    language: str
    final_outcome: str | None
    reminder_sent: bool
    messages: list[TranscriptMessage]
    timeline: list[dict[str, Any]]
    timeline_tms_error: str | None
    llm_calls: int
    llm_cost_inr: float


@router.get("/conversations/{conversation_id}", response_model=ConversationView)
async def view_conversation(conversation_id: str, request: Request, timeline: bool = True) -> ConversationView:
    svc = get_services(request)
    _require_enabled(svc)
    try:
        conv_uuid = uuid.UUID(conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="unknown conversation") from exc
    async with svc.sessionmaker() as session:
        conv = await session.get(Conversation, conv_uuid)
        ndr = await session.get(NDR, conv.ndr_id) if conv else None
        if conv is None or ndr is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        msgs = (await session.execute(
            select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at, Message.id)
        )).scalars().all()
        calls, cost = (await session.execute(
            select(func.count(LLMCall.id), func.coalesce(func.sum(LLMCall.cost_inr), 0.0))
            .where(LLMCall.conversation_id == conv.id)
        )).one()
        tl: dict[str, Any] = {"events": [], "tms_error": None}
        if timeline:
            tenant = await session.get(Tenant, ndr.tenant_id)
            tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc)) if tenant else None
            tl = await merged_timeline(session, tms, ndr)
        return ConversationView(
            conversation_id=str(conv.id), awb=ndr.awb, state=conv.state, controller=conv.controller,
            channel=conv.channel, language=conv.language, final_outcome=conv.final_outcome,
            reminder_sent=conv.reminder_at is not None,
            messages=[TranscriptMessage(sender=m.sender, text=m.text,
                                        at=m.created_at.isoformat().replace("+00:00", "Z")) for m in msgs],
            timeline=tl["events"], timeline_tms_error=tl["tms_error"], llm_calls=int(calls or 0),
            llm_cost_inr=round(float(cost or 0.0), 4),
        )
