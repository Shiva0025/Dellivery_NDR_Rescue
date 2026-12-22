"""The evaluation API. Paths and JSON shapes are fixed by the problem statement; do not rename them.

POST /api/eval/conversations                 {"awb", "tms_api_key"} -> {"conversation_id", "messages": [{"text"}]}
POST /api/eval/conversations/{id}/messages   {"text"}               -> {"messages": [{"text"}]}

Enabled only when EVAL_ENDPOINTS_ENABLED=true (404 otherwise). A reply is returned only after any
TMS write-back for that turn has finished (or been parked in the outbox after retries).
"""

import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.agent.conversations import ConversationError, post_message, start_conversation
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
