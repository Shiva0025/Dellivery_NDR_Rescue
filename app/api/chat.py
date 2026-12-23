"""The customer's WhatsApp-style web chat (page: app/static/chat.*), reached by a signed link.

/chat/{token}                     the page (token = conversation id + HMAC, app/security.py)
GET  /api/chat/{token}            the transcript the customer sees (bot, agent and own messages)
POST /api/chat/{token}/messages   {"text"} -> {"messages": [{"text"}]}: the same engine as the eval API
GET  /api/chat/{token}/stream     server-sent events when this conversation changes (a reminder,
                                  an agent's reply, a background write landing)

In production the link would go out by SMS or WhatsApp; the demo shows it in the console.
"""

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agent.conversations import ConversationError, post_message
from app.events import sse_stream
from app.models import NDR, Conversation, Message
from app.security import parse_chat_token
from app.services import Services

router = APIRouter(prefix="/api/chat", tags=["chat"])

VISIBLE = ("bot", "agent", "customer")


def _svc(request: Request) -> Services:
    return request.app.state.services


def conversation_for(svc: Services, token: str) -> uuid.UUID:
    cid = parse_chat_token(svc.settings.session_secret, token)
    try:
        return uuid.UUID(cid or "")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="this chat link is not valid") from exc


@router.get("/{token}")
async def transcript(token: str, request: Request) -> dict[str, Any]:
    svc = _svc(request)
    conv_id = conversation_for(svc, token)
    async with svc.sessionmaker() as session:
        conv = await session.get(Conversation, conv_id)
        ndr = await session.get(NDR, conv.ndr_id) if conv else None
        if conv is None or ndr is None:
            raise HTTPException(status_code=404, detail="this chat link is not valid")
        msgs = (await session.execute(
            select(Message).where(Message.conversation_id == conv.id, Message.sender.in_(VISIBLE))
            .order_by(Message.created_at, Message.id)
        )).scalars().all()
    return {
        "brand": ndr.brand, "awb": ndr.awb, "state": conv.state,
        "closed": conv.state in ("OPTED_OUT", "SUPERSEDED"),
        "messages": [{"sender": m.sender, "text": m.text, "at": m.created_at.isoformat().replace("+00:00", "Z")}
                     for m in msgs],
    }


class ChatMessage(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@router.post("/{token}/messages")
async def send(token: str, body: ChatMessage, request: Request) -> dict[str, Any]:
    svc = _svc(request)
    conv_id = conversation_for(svc, token)
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="empty message")
    try:
        replies = await post_message(svc, conv_id, text)
    except ConversationError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return {"messages": [{"text": t} for t in replies]}


@router.get("/{token}/stream")
async def stream(token: str, request: Request) -> StreamingResponse:
    svc = _svc(request)
    conv_id = conversation_for(svc, token)
    cid = str(conv_id)
    return StreamingResponse(sse_stream(request.is_disconnected, match=lambda convs, _ndrs: cid in convs),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
