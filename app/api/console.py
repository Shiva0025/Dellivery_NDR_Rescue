"""Ops console API (the page itself is app/static/console.*). Every route needs a console login.

- Queue: one row per NDR (its latest conversation), filterable, with live updates over SSE.
- Conversation view: transcript, shipment details (phone masked), outbox rows and the merged timeline.
- Takeover / release: an agent takes a conversation from the bot and gives it back. Only the
  controller changes, never the state, so a write parked in the outbox still lands.
- Agent replies: blocked after STOP, and checked by the same no-promise filter as the bot.
- Manual outcomes: the agent books through the same draft, payload and outbox row as the bot, so a
  second booking for one NDR is impossible whoever asks for it.
- Metrics, counted per NDR. "Saved" excludes RTO; "delivered" needs TMS delivery events, which the
  sandbox does not produce.
- Demo seeding (ops head): fresh sandbox NDRs on TMS_API_KEY, contacted like any other.

The TMS timeline costs one request from the tenant's 30 a minute (an evaluator's key included), so
the page asks for it when a conversation is opened or after an action, never on every live update.
"""

import asyncio
import logging
import re
import statistics
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select

from app.agent import templates as tpl
from app.agent.brand import (
    ALL_LANGUAGES,
    DEFAULT_RULES,
    OPTIONAL_ACTIONS,
    TONES,
    load_rules,
    normalise,
    rules_from_row,
)
from app.agent.conversations import is_locally_opted_out, store_messages, turn_context
from app.agent.dates import SLOTS, check_day, slot_available
from app.agent.engine import Turn
from app.agent.timeline import merged_timeline
from app.auth import (
    COOKIE,
    SESSION_HOURS,
    CurrentUser,
    SessionUser,
    authenticate,
    make_session,
    require_ops_head,
)
from app.events import sse_stream
from app.ingest import ingest_awb
from app.models import NDR, BrandSettings, Conversation, LLMCall, Message, OutboxWrite, Tenant, TimelineEvent, User
from app.security import chat_token, decrypt
from app.services import Services
from app.tms import TMSAuthError, TMSRejected, TMSUnavailable

log = logging.getLogger("console")

router = APIRouter(prefix="/api/console", tags=["console"])

LIST_CAP = 2000
SAVED = ("reattempt", "address", "prepaid")
QUEUES = ("needs_agent", "with_agent", "no_reply", "write_pending", "active", "resolved", "closed", "opted_out")
PIN_RE = re.compile(r"^[1-9]\d{5}$")
AGENT_NOTE = "Booked by Dellivery ops from the NDR rescue console"
SEED_REASONS = ("CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "FUTURE_DELIVERY_REQUESTED", "CUSTOMER_REFUSED",
                "COD_NOT_READY")
SEED_LANGS = ("en", "hinglish", "hi", "ta")
SEED_NAMES = ("Aarav Demo", "Diya Demo", "Kabir Demo", "Meera Demo", "Rohan Demo", "Sana Demo", "Tara Demo",
              "Vikram Demo")


def _svc(request: Request) -> Services:
    return request.app.state.services


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def queue_of(conv: Conversation) -> str:
    if conv.state == "OPTED_OUT":
        return "opted_out"
    if conv.state == "RESOLVED":
        return "resolved"
    if conv.controller == "human":
        return "with_agent" if conv.assigned_user else "needs_agent"
    if conv.state == "HANDED_OFF":
        return "no_reply"  # silent after the reminder; the bot still answers a late reply
    if conv.state == "WRITE_PENDING":
        return "write_pending"
    if conv.state in ("CLOSED_POLITE", "SUPERSEDED"):
        return "closed"
    return "active"


def _masked_phone(ndr: NDR) -> str:
    if not ndr.phone_enc:
        return ""
    try:
        phone = decrypt(ndr.phone_enc)
    except Exception:
        return "hidden"
    return ("*" * max(len(phone) - 4, 0)) + phone[-4:]


def _parse_uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="unknown conversation") from exc


async def _ndr_id_of(svc: Services, conv_id: uuid.UUID) -> str:
    async with svc.sessionmaker() as session:
        conv = await session.get(Conversation, conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return conv.ndr_id


async def _emails(session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = (await session.execute(select(User.id, User.email).where(User.id.in_(ids)))).all()
    return {uid: email for uid, email in rows}


# ---------------------------------------------------------------------- login


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=256)
    password: str = Field(min_length=1, max_length=256)


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, str]:
    svc = _svc(request)
    user = await authenticate(svc, body.email, body.password)
    if user is None:
        raise HTTPException(status_code=401, detail="wrong email or password")
    response.set_cookie(COOKIE, make_session(svc.settings.session_secret, user), max_age=SESSION_HOURS * 3600,
                        httponly=True, samesite="lax", secure=svc.settings.app_env == "production", path="/")
    return {"email": user.email, "role": user.role}


@router.post("/logout")
async def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
async def me(user: CurrentUser) -> dict[str, str]:
    return {"email": user.email, "role": user.role}


# ---------------------------------------------------------------------- queue


async def _latest_per_ndr(session, *conditions) -> list[tuple[Conversation, NDR]]:
    rows = (await session.execute(
        select(Conversation, NDR).join(NDR, NDR.ndr_id == Conversation.ndr_id).where(*conditions)
        # Newest first; at the same instant the live conversation beats the one it superseded.
        .order_by(Conversation.opened_at.desc(), case((Conversation.state == "SUPERSEDED", 1), else_=0),
                  Conversation.id).limit(LIST_CAP)
    )).all()
    seen: set[str] = set()
    latest = []
    for conv, ndr in rows:
        if ndr.ndr_id not in seen:
            seen.add(ndr.ndr_id)
            latest.append((conv, ndr))
    return latest


@router.get("/conversations")
async def list_conversations(request: Request, user: CurrentUser,
                             queue: str | None = None, reason: str | None = None, brand: str | None = None,
                             channel: str | None = None, language: str | None = None, q: str | None = None,
                             limit: int = 300) -> dict[str, Any]:
    svc = _svc(request)
    conditions = []
    if reason:
        conditions.append(NDR.reason_code == reason)
    if brand:
        conditions.append(NDR.brand == brand)
    if channel:
        conditions.append(Conversation.channel == channel)
    if language:
        conditions.append(Conversation.language == language)
    if q:
        conditions.append(NDR.awb.contains(q.strip().upper()))
    async with svc.sessionmaker() as session:
        latest = await _latest_per_ndr(session, *conditions)
        counts = {name: 0 for name in QUEUES}
        for conv, _ in latest:
            counts[queue_of(conv)] += 1
        if queue:
            latest = [(c, n) for c, n in latest if queue_of(c) == queue]
        latest = latest[:max(1, min(limit, 500))]
        ndr_ids = [n.ndr_id for _, n in latest]
        outbox = {r.ndr_id: r for r in (await session.execute(
            select(OutboxWrite).where(OutboxWrite.ndr_id.in_(ndr_ids), OutboxWrite.kind == "outcome")
        )).scalars()} if ndr_ids else {}
        emails = await _emails(session, {c.assigned_user for c, _ in latest if c.assigned_user})
        brands = sorted(b for (b,) in (await session.execute(select(NDR.brand).distinct())).all() if b)
    rows = []
    for conv, ndr in latest:
        ob = outbox.get(ndr.ndr_id)
        last = max(t for t in (conv.opened_at, conv.last_bot_at, conv.last_customer_at) if t)
        rows.append({
            "id": str(conv.id), "awb": ndr.awb, "brand": ndr.brand, "reason": ndr.reason_code,
            "customer": (ndr.customer_name or "").split(" ")[0], "state": conv.state, "queue": queue_of(conv),
            "controller": conv.controller, "assigned": emails.get(conv.assigned_user) if conv.assigned_user else None,
            "language": conv.language, "channel": conv.channel, "opened_at": _iso(conv.opened_at),
            "last_activity": _iso(last), "final_outcome": conv.final_outcome,
            "outbox": {"action": ob.action, "status": ob.status} if ob else None,
        })
    return {"rows": rows, "counts": counts, "brands": brands}


# ---------------------------------------------------------------------- one conversation


@router.get("/conversations/{conversation_id}")
async def conversation_detail(conversation_id: str, request: Request, user: CurrentUser,
                              tms: bool = True) -> dict[str, Any]:
    svc = _svc(request)
    conv_id = _parse_uuid(conversation_id)
    async with svc.sessionmaker() as session:
        conv = await session.get(Conversation, conv_id)
        ndr = await session.get(NDR, conv.ndr_id) if conv else None
        if conv is None or ndr is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        msgs = (await session.execute(
            select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at, Message.id)
        )).scalars().all()
        outbox = (await session.execute(
            select(OutboxWrite).where(OutboxWrite.ndr_id == ndr.ndr_id).order_by(OutboxWrite.created_at)
        )).scalars().all()
        history = (await session.execute(
            select(Conversation.id, Conversation.state, Conversation.channel, Conversation.opened_at)
            .where(Conversation.ndr_id == ndr.ndr_id).order_by(Conversation.opened_at)
        )).all()
        client = None
        if tms:
            tenant = await session.get(Tenant, ndr.tenant_id)
            client = svc.tms_factory(decrypt(tenant.tms_api_key_enc)) if tenant else None
        timeline = await merged_timeline(session, client, ndr)
        emails = await _emails(session, {conv.assigned_user} if conv.assigned_user else set())
        opted_out = conv.state == "OPTED_OUT" or await is_locally_opted_out(session, ndr, svc.settings.opt_out_scope)
        rules = DEFAULT_RULES if conv.channel == "eval" else await load_rules(session, ndr.brand)
    mine = conv.controller == "human" and (str(conv.assigned_user) == user.id or user.role == "ops_head")
    return {
        "id": str(conv.id), "state": conv.state, "queue": queue_of(conv), "controller": conv.controller,
        "assigned": emails.get(conv.assigned_user) if conv.assigned_user else None, "language": conv.language,
        "channel": conv.channel, "final_outcome": conv.final_outcome, "opened_at": _iso(conv.opened_at),
        "resolved_at": _iso(conv.resolved_at), "reminder_sent": conv.reminder_at is not None,
        "opted_out": opted_out, "can_reply": mine and not opted_out and conv.state != "SUPERSEDED",
        "chat_url": f"/chat/{chat_token(svc.settings.session_secret, conv.id)}",
        "shipment": {
            "ndr_id": ndr.ndr_id, "awb": ndr.awb, "brand": ndr.brand, "reason": ndr.reason_code,
            "courier_remark": ndr.courier_remark, "attempt_no": ndr.attempt_no, "attempted_at": _iso(ndr.attempted_at),
            "payment_mode": ndr.payment_mode, "cod_amount": ndr.cod_amount, "customer": ndr.customer_name,
            "phone": _masked_phone(ndr), "address": ndr.address or {}, "items": ndr.items or [],
        },
        "messages": [{"sender": m.sender, "text": m.text, "at": _iso(m.created_at)} for m in msgs],
        "outbox": [{"kind": r.kind, "action": r.action, "status": r.status, "attempts": r.attempts,
                    "idempotency_key": r.idempotency_key, "payload": r.payload, "last_error": r.last_error,
                    "next_try_at": _iso(r.next_try_at)} for r in outbox],
        "history": [{"id": str(i), "state": s, "channel": ch, "opened_at": _iso(o)} for i, s, ch, o in history],
        "timeline": timeline["events"], "timeline_tms": tms, "timeline_tms_error": timeline["tms_error"],
        "slots": list(SLOTS),
        # What the bot may do in this conversation (eval API conversations always use the defaults).
        "brand_rules": {**rules.as_dict(), "eval_defaults": conv.channel == "eval"},
    }


# ---------------------------------------------------------------------- takeover, release, replies, outcomes


class _Locked:
    """The conversation and NDR locks (the same order as a customer message), then a session."""

    def __init__(self, svc: Services, conv_id: uuid.UUID, ndr_id: str):
        self.svc, self.conv_id, self.ndr_id = svc, conv_id, ndr_id

    async def __aenter__(self):
        self.l1 = self.svc.lock_for(str(self.conv_id))
        self.l2 = self.svc.lock_for(f"ndr:{self.ndr_id}")
        await self.l1.acquire()
        await self.l2.acquire()
        self.session = self.svc.sessionmaker()
        return await self.session.__aenter__()

    async def __aexit__(self, *exc):
        try:
            await self.session.__aexit__(*exc)
        finally:
            self.l2.release()
            self.l1.release()


def _event(session, ndr: NDR, type_: str, actor: str, now: datetime, **payload: object) -> None:
    session.add(TimelineEvent(awb=ndr.awb, ndr_id=ndr.ndr_id, at=now, type=type_, actor=actor, payload=payload))


async def _load(session, conv_id: uuid.UUID) -> tuple[Conversation, NDR]:
    conv = await session.get(Conversation, conv_id)
    ndr = await session.get(NDR, conv.ndr_id) if conv else None
    if conv is None or ndr is None:
        raise HTTPException(status_code=404, detail="unknown conversation")
    return conv, ndr


def _require_mine(conv: Conversation, user: SessionUser) -> None:
    if conv.controller != "human":
        raise HTTPException(status_code=409, detail="take over the conversation first")
    if conv.assigned_user and str(conv.assigned_user) != user.id and user.role != "ops_head":
        raise HTTPException(status_code=409, detail="another agent has this conversation")


@router.post("/conversations/{conversation_id}/takeover")
async def takeover(conversation_id: str, request: Request, user: CurrentUser) -> dict:
    svc = _svc(request)
    conv_id = _parse_uuid(conversation_id)
    async with _Locked(svc, conv_id, await _ndr_id_of(svc, conv_id)) as session:
        conv, ndr = await _load(session, conv_id)
        if conv.state in ("OPTED_OUT", "SUPERSEDED"):
            raise HTTPException(status_code=409, detail=f"conversation is {conv.state.lower()}")
        if conv.assigned_user and str(conv.assigned_user) != user.id and user.role != "ops_head":
            raise HTTPException(status_code=409, detail="another agent has this conversation")
        conv.controller, conv.assigned_user = "human", uuid.UUID(user.id)
        _event(session, ndr, "TAKEN_OVER", user.actor, svc.clock())
        await session.commit()
    return {"ok": True}


@router.post("/conversations/{conversation_id}/release")
async def release(conversation_id: str, request: Request, user: CurrentUser) -> dict:
    svc = _svc(request)
    conv_id = _parse_uuid(conversation_id)
    async with _Locked(svc, conv_id, await _ndr_id_of(svc, conv_id)) as session:
        conv, ndr = await _load(session, conv_id)
        _require_mine(conv, user)
        now = svc.clock()
        conv.controller, conv.assigned_user = "bot", None
        messages: list[str] = []
        pending = (conv.state_data or {}).get("pending")
        if conv.state in ("HANDED_OFF", "CONFIRMING"):
            conv.unclear_count = conv.offtopic_count = 0
        waiting_for_yes = conv.state in ("HANDED_OFF", "CONFIRMING") and pending == "confirm"
        if waiting_for_yes and await _spoken_since_bot(session, conv):
            # The bot was waiting for a "yes" to its proposal, and someone spoke since (an agent may have
            # offered something else). Repeat the proposal, so the next "yes" confirms what is on the table.
            tenant = await session.get(Tenant, ndr.tenant_id)
            tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc))
            turn = Turn(await turn_context(svc, session, tms, conv, ndr, now))
            try:
                turn.ask("confirm")
                if turn.pending == "confirm":  # ask() falls back to the outcome question if nothing is left
                    conv.state = "CONFIRMING"
            except (KeyError, ValueError):  # an incomplete draft: ask for the outcome again instead
                turn.out.clear()
                turn.ask("choice")
                conv.state = "COLLECTING"
            messages = turn.save()
        elif conv.state == "HANDED_OFF":
            # Back to the bot: it answers the customer's next message from where the dialogue was.
            conv.state = "COLLECTING"
            data = dict(conv.state_data or {})
            data["pending"] = data.get("pending") or "choice"
            conv.state_data = data
        _event(session, ndr, "RELEASED", user.actor, now)
        store_messages(session, conv, "bot", messages, now)
        await session.commit()
    return {"ok": True, "messages": messages}


async def _spoken_since_bot(session, conv: Conversation) -> bool:
    """Did the customer or an agent write after the bot's last message?"""
    last_bot = (await session.execute(
        select(func.max(Message.created_at)).where(Message.conversation_id == conv.id, Message.sender == "bot")
    )).scalar()
    q = select(Message.id).where(Message.conversation_id == conv.id, Message.sender.in_(("agent", "customer")))
    if last_bot is not None:
        q = q.where(Message.created_at > last_bot)
    return (await session.execute(q.limit(1))).first() is not None


class ReplyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@router.post("/conversations/{conversation_id}/reply")
async def reply(conversation_id: str, body: ReplyRequest, request: Request,
                user: CurrentUser) -> dict:
    svc = _svc(request)
    conv_id = _parse_uuid(conversation_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="empty message")
    if tpl.agent_text_violation(text):
        raise HTTPException(status_code=422, detail="Replies cannot promise refunds, discounts, cashback, "
                                                    "money back or free delivery. Please rephrase.")
    async with _Locked(svc, conv_id, await _ndr_id_of(svc, conv_id)) as session:
        conv, ndr = await _load(session, conv_id)
        _require_mine(conv, user)
        if conv.state in ("OPTED_OUT", "SUPERSEDED") or await is_locally_opted_out(session, ndr,
                                                                                   svc.settings.opt_out_scope):
            raise HTTPException(status_code=409, detail="the customer said STOP: no more messages")
        now = svc.clock()
        store_messages(session, conv, "agent", [text], now)
        _event(session, ndr, "AGENT_MESSAGE", user.actor, now, chars=len(text))
        await session.commit()
    return {"ok": True}


class ActionRequest(BaseModel):
    action: Literal["reattempt", "address", "prepaid", "rto"]
    note: str = Field(min_length=3, max_length=200, description="how the customer agreed")
    date: str | None = None
    slot: str | None = None
    line1: str | None = Field(default=None, max_length=200)
    landmark: str | None = Field(default=None, max_length=120)
    pincode: str | None = None
    reason: str | None = Field(default=None, max_length=60)


async def _action_fields(svc: Services, body: ActionRequest, ndr: NDR, tms, now: datetime) -> dict[str, Any]:
    if body.action == "reattempt":
        try:
            day = date.fromisoformat(body.date or "")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="pick a date") from exc
        problem = check_day(day, now)
        if problem != "ok":
            raise HTTPException(status_code=422, detail=f"that date is not bookable ({problem.replace('_', ' ')})")
        if body.slot not in SLOTS or not slot_available(day, body.slot, now, svc.windows):
            raise HTTPException(status_code=422, detail="that slot is not open any more")
        return {"date": day.isoformat(), "slot": body.slot, "note": AGENT_NOTE}
    if body.action == "address":
        line1, pin = (body.line1 or "").strip(), (body.pincode or "").strip()
        if not line1 or not PIN_RE.match(pin):
            raise HTTPException(status_code=422, detail="enter the address line and a 6-digit pincode")
        try:
            check = await tms.check_pincode(pin)
        except (TMSUnavailable, TMSRejected, TMSAuthError) as exc:
            raise HTTPException(status_code=503, detail="could not check the pincode with the TMS") from exc
        if not check.get("serviceable"):
            raise HTTPException(status_code=422, detail=f"pincode {pin} is not serviceable")
        return {"line1": line1, "landmark": (body.landmark or "").strip() or None, "pincode": pin}
    if body.action == "prepaid":
        if (ndr.payment_mode or "").upper() != "COD":
            raise HTTPException(status_code=422, detail="this order is not cash on delivery")
        return {}
    return {"reason": (body.reason or "customer_refused").strip() or "customer_refused"}


@router.post("/conversations/{conversation_id}/action")
async def action(conversation_id: str, body: ActionRequest, request: Request,
                 user: CurrentUser) -> dict:
    svc = _svc(request)
    conv_id = _parse_uuid(conversation_id)
    async with _Locked(svc, conv_id, await _ndr_id_of(svc, conv_id)) as session:
        conv, ndr = await _load(session, conv_id)
        _require_mine(conv, user)
        if conv.state in ("OPTED_OUT", "SUPERSEDED") or await is_locally_opted_out(session, ndr,
                                                                                   svc.settings.opt_out_scope):
            raise HTTPException(status_code=409, detail=f"conversation is {conv.state.lower()}; nothing is written")
        tenant = await session.get(Tenant, ndr.tenant_id)
        tms = svc.tms_factory(decrypt(tenant.tms_api_key_enc))
        now = svc.clock()
        fields = await _action_fields(svc, body, ndr, tms, now)
        turn = Turn(await turn_context(svc, session, tms, conv, ndr, now))
        result = await turn.agent_action(body.action, fields, user.actor, body.note.strip())
        messages = turn.save()
        if conv.state not in ("OPTED_OUT", "SUPERSEDED"):
            store_messages(session, conv, "agent", messages, now)
        await session.commit()
    if result.status == "pending" and result.code == "EARLIER_WRITE_UNRESOLVED":
        raise HTTPException(status_code=409, detail="an earlier write for this shipment is still unresolved (the TMS "
                                                    "is not answering); nothing new was written, try again later")
    if result.status == "conflict":
        raise HTTPException(status_code=409, detail="this shipment already has a booked outcome; nothing new "
                                                    "was written")
    if result.status == "rejected":
        raise HTTPException(status_code=422, detail=f"the TMS rejected it: {result.code} {result.message or ''}")
    return {"status": result.status, "replayed": result.replayed, "messages": messages}


# ---------------------------------------------------------------------- brand rules (G2)

BRAND_NOTE = ("These rules bind the bot in web-chat conversations: its tone, the outcomes it may offer and book, "
              "and the languages it replies in. Re-attempt is always allowed. Conversations opened through the "
              "eval API always use the defaults. Agents can still book any outcome by hand from the console.")


class BrandRulesRequest(BaseModel):
    brand: str = Field(min_length=1, max_length=128)
    tone: str
    actions: list[str]
    languages: list[str]


class BrandName(BaseModel):
    brand: str = Field(min_length=1, max_length=128)


def _brand_row(brand: str, row: BrandSettings | None) -> dict[str, Any]:
    return {"brand": brand, **rules_from_row(row).as_dict(), "customised": row is not None}


async def _known_brand(session, brand: str) -> bool:
    found = await session.execute(select(NDR.ndr_id).where(NDR.brand == brand).limit(1))
    return found.first() is not None or await session.get(BrandSettings, brand) is not None


@router.get("/brands")
async def list_brands(request: Request, user: CurrentUser) -> dict[str, Any]:
    svc = _svc(request)
    async with svc.sessionmaker() as session:
        names = set((await session.execute(select(NDR.brand).where(NDR.brand.is_not(None)).distinct())).scalars())
        rows = {r.brand: r for r in (await session.execute(select(BrandSettings))).scalars()}
    return {
        "brands": [_brand_row(b, rows.get(b)) for b in sorted(names | set(rows))],
        "tones": list(TONES), "optional_actions": list(OPTIONAL_ACTIONS), "languages": list(ALL_LANGUAGES),
        "can_edit": user.role == "ops_head", "note": BRAND_NOTE,
    }


@router.put("/brands")
async def save_brand(body: BrandRulesRequest, request: Request, user: CurrentUser) -> dict[str, Any]:
    require_ops_head(user)
    try:
        rules = normalise(body.tone, body.actions, body.languages)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    svc = _svc(request)
    async with svc.sessionmaker() as session:
        if not await _known_brand(session, body.brand):
            raise HTTPException(status_code=404, detail="unknown brand")
        row = await session.get(BrandSettings, body.brand)
        if row is None:
            row = BrandSettings(brand=body.brand)
            session.add(row)
        row.tone, row.allowed_actions, row.languages = rules.tone, list(rules.actions), list(rules.languages)
        await session.commit()
        log.info("brand rules for %s set by %s: %s", body.brand, user.role, rules.as_dict())
        return _brand_row(body.brand, row)


@router.post("/brands/reset")
async def reset_brand(body: BrandName, request: Request, user: CurrentUser) -> dict[str, Any]:
    require_ops_head(user)
    svc = _svc(request)
    async with svc.sessionmaker() as session:
        row = await session.get(BrandSettings, body.brand)
        if row is not None:
            await session.delete(row)
            await session.commit()
            log.info("brand rules for %s reset to the defaults by %s", body.brand, user.role)
    return _brand_row(body.brand, None)


# ---------------------------------------------------------------------- metrics


@router.get("/metrics")
async def metrics(request: Request, user: CurrentUser, channel: str | None = None) -> dict:
    svc = _svc(request)
    async with svc.sessionmaker() as session:
        q = select(Conversation, NDR).join(NDR, NDR.ndr_id == Conversation.ndr_id)
        if channel:
            q = q.where(Conversation.channel == channel)
        rows = (await session.execute(q)).all()
        cost = (await session.execute(
            select(func.coalesce(func.sum(LLMCall.cost_inr), 0.0))
            .join(Conversation, Conversation.id == LLMCall.conversation_id)
            .where(*([Conversation.channel == channel] if channel else []))
        )).scalar_one()
    per_ndr: dict[str, list[tuple[Conversation, NDR]]] = {}
    for conv, ndr in rows:
        per_ndr.setdefault(ndr.ndr_id, []).append((conv, ndr))
    contacted = within_30 = replied = saved = rto = handoffs = no_reply = opted_out = write_pending = 0
    ttr: list[float] = []
    for convs in per_ndr.values():
        convs.sort(key=lambda cn: (cn[0].opened_at, cn[0].state != "SUPERSEDED"))
        first, ndr = convs[0]
        latest = convs[-1][0]
        outcome = next((c for c, _ in convs if c.final_outcome), None)
        if any(c.last_bot_at for c, _ in convs):
            contacted += 1
            if first.opened_at - ndr.attempted_at <= timedelta(minutes=30):
                within_30 += 1
        if any(c.first_reply_at for c, _ in convs):
            replied += 1
        if outcome is not None:
            saved += outcome.final_outcome in SAVED
            rto += outcome.final_outcome == "rto"
            if outcome.resolved_at:
                ttr.append((outcome.resolved_at - outcome.opened_at).total_seconds() / 60)
        q_latest = queue_of(latest)
        handoffs += q_latest in ("needs_agent", "with_agent")
        no_reply += q_latest == "no_reply"
        opted_out += q_latest == "opted_out"
        write_pending += q_latest == "write_pending"

    def pct(n: int, d: int) -> float | None:
        return round(100 * n / d, 1) if d else None

    return {
        "ndrs": len(per_ndr), "contacted": contacted, "contacted_within_30_min_pct": pct(within_30, contacted),
        "replied": replied, "resolved": saved + rto, "saved": saved, "rto": rto,
        "saved_pct": pct(saved, contacted), "delivered": None,
        "delivered_note": "needs TMS delivery events after the re-attempt; the sandbox has none",
        "median_ttr_minutes": round(statistics.median(ttr), 1) if ttr else None,
        "llm_cost_inr": round(float(cost or 0.0), 2),
        "inr_per_saved": round(float(cost or 0.0) / saved, 2) if saved else None,
        "handoffs": handoffs, "no_reply": no_reply, "opted_out": opted_out, "write_pending": write_pending,
    }


# ---------------------------------------------------------------------- demo seeding


class SeedRequest(BaseModel):
    count: int = Field(default=6, ge=1, le=20)


async def _seed(svc: Services, count: int) -> None:
    state = svc.seed
    key = svc.settings.tms_api_key
    try:
        tms = svc.tms_factory(key)
        for i in range(count):
            n = state["requested_total"] + i
            reason = SEED_REASONS[n % len(SEED_REASONS)]
            lang = SEED_LANGS[(n // len(SEED_REASONS)) % len(SEED_LANGS)]
            try:
                created = await tms.sandbox_create_ndr(reason, lang, SEED_NAMES[n % len(SEED_NAMES)],
                                                       priority="background")
                state["created"] += 1
                stats = await ingest_awb(svc, key, str(created["awb"]), source="seed")
                state["contacted"] += stats.contacted
            except Exception as exc:  # keep going; the poller also picks up anything that was created
                state["errors"] += 1
                state["last_error"] = _seed_error(exc)
                log.warning("demo seed %d/%d failed: %s", i + 1, count, state["last_error"])
    finally:
        state["running"] = False
        state["finished_at"] = _iso(svc.clock())
        state["requested_total"] += count


def _seed_error(exc: Exception) -> str:
    """Why a seed failed, short enough for the console and free of secrets (never the key)."""
    if isinstance(exc, TMSAuthError):
        return "the TMS refused TMS_API_KEY (401): set a valid sandbox tenant key on this deployment"
    if isinstance(exc, TMSRejected):
        return f"the TMS refused it: {exc.status} {exc.code} {exc.message[:100]}".strip()
    if isinstance(exc, TMSUnavailable):
        return "the TMS did not answer (retries ran out); try again later"
    return f"unexpected {type(exc).__name__}"


@router.get("/seed")
async def seed_status(request: Request, user: CurrentUser) -> dict:
    svc = _svc(request)
    return {"enabled": bool(svc.settings.tms_api_key), "max": svc.settings.seed_max,
            "cooldown_seconds": svc.settings.seed_cooldown_seconds,
            **{k: v for k, v in svc.seed.items() if k != "started"}}


@router.post("/seed", status_code=202)
async def seed(body: SeedRequest, request: Request, user: CurrentUser) -> dict:
    require_ops_head(user)
    svc = _svc(request)
    s = svc.settings
    if not s.tms_api_key:
        raise HTTPException(status_code=400, detail="no TMS_API_KEY on this deployment")
    now = svc.clock()
    started = svc.seed.get("started")
    if svc.seed.get("running"):
        raise HTTPException(status_code=409, detail="seeding is already running")
    if started and now - started < timedelta(seconds=s.seed_cooldown_seconds):
        wait = int(s.seed_cooldown_seconds - (now - started).total_seconds())
        raise HTTPException(status_code=429, detail=f"seeded a moment ago; try again in {wait} s")
    count = min(body.count, s.seed_max)
    svc.seed.update(running=True, started=now, started_at=_iso(now), count=count, created=0, contacted=0, errors=0,
                    last_error=None, requested_total=svc.seed.get("requested_total", 0))
    task = asyncio.create_task(_seed(svc, count))
    svc.background.add(task)
    task.add_done_callback(svc.background.discard)
    return {"started": count}


# ---------------------------------------------------------------------- live updates


@router.get("/stream")
async def stream(request: Request, user: CurrentUser) -> StreamingResponse:
    return StreamingResponse(sse_stream(request.is_disconnected), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
