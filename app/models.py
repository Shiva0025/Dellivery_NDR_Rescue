"""Data model (see ARCHITECTURE.md section 6).

Generic column types (JSON, not JSONB/ARRAY) keep the schema portable: Postgres in production,
SQLite in unit tests.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, ForeignKey, Integer, LargeBinary, Numeric, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, UTCDateTime


def utcnow() -> datetime:
    return datetime.now(UTC)


class Tenant(Base):
    """A TMS API key we operate under (our own, or one passed in by the evaluator)."""

    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    tms_api_key_enc: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class BrandSettings(Base):
    __tablename__ = "brand_settings"

    brand: Mapped[str] = mapped_column(String(128), primary_key=True)
    tone: Mapped[str] = mapped_column(String(32), default="friendly")
    allowed_actions: Mapped[list[str]] = mapped_column(
        JSON, default=lambda: ["reattempt", "address", "prepaid", "rto"]
    )
    languages: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["en", "hi", "hinglish", "ta"])


class NDR(Base):
    __tablename__ = "ndrs"

    ndr_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    brand: Mapped[str] = mapped_column(String(128), index=True)
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    courier_remark: Mapped[str] = mapped_column(Text, default="")
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    attempted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    payment_mode: Mapped[str] = mapped_column(String(32), default="COD")
    cod_amount: Mapped[int] = mapped_column(Integer, default=0)
    customer_name: Mapped[str] = mapped_column(String(256), default="")
    # PII: the phone is stored encrypted and as a salted hash for opt-out lookups. It is never logged.
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    phone_hash: Mapped[str] = mapped_column(String(64), index=True, default="")
    preferred_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    address: Mapped[dict] = mapped_column(JSON, default=dict)
    items: Mapped[list] = mapped_column(JSON, default=list)
    tms_status: Mapped[str] = mapped_column(String(32), default="NDR")
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # Not unique: a repeated start on the same AWB opens a new conversation and marks the old one
    # SUPERSEDED. Exactly-once writes are guaranteed by outbox_writes, not by this table.
    ndr_id: Mapped[str] = mapped_column(ForeignKey("ndrs.ndr_id"), index=True)
    state: Mapped[str] = mapped_column(String(32), default="OPENED", index=True)
    language: Mapped[str] = mapped_column(String(16), default="en")
    channel: Mapped[str] = mapped_column(String(16), default="webchat")
    controller: Mapped[str] = mapped_column(String(8), default="bot")  # bot | human
    assigned_user: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    draft_outcome: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    final_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    offtopic_count: Mapped[int] = mapped_column(Integer, default=0)
    unclear_count: Mapped[int] = mapped_column(Integer, default=0)
    # Engine working memory: the question we are waiting on and the values collected so far.
    state_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    first_reply_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    reminder_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # Who spoke last, and when: the scheduler sends one reminder, then hands off, while the bot is the
    # one waiting. Silence never counts as consent.
    last_bot_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    last_customer_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    sender: Mapped[str] = mapped_column(String(16))  # bot | customer | agent | system
    text: Mapped[str] = mapped_column(Text)
    text_masked: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class TimelineEvent(Base):
    """Append-only, chronological history of everything that happened to a shipment."""

    __tablename__ = "timeline_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    ndr_id: Mapped[str] = mapped_column(String(64), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)
    type: Mapped[str] = mapped_column(String(48))
    actor: Mapped[str] = mapped_column(String(32))  # system | bot | customer | agent:<id> | tms
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


class OutboxWrite(Base):
    """At most one outcome write (and one opt-out write) per NDR.

    The unique (ndr_id, kind) and the unique, deterministic idempotency_key make a double booking
    impossible, even across retries, restarts and lost acknowledgements.
    """

    __tablename__ = "outbox_writes"
    __table_args__ = (UniqueConstraint("ndr_id", "kind", name="uq_outbox_ndr_kind"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    ndr_id: Mapped[str] = mapped_column(ForeignKey("ndrs.ndr_id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="outcome")  # outcome | optout
    action: Mapped[str] = mapped_column(String(32))  # reattempt | address | prepaid | rto | opt_out
    version: Mapped[int] = mapped_column(Integer, default=1)  # bumped only after a permanent 4xx
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_try_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    tms_response: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class LLMCall(Base):
    __tablename__ = "llm_calls"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[float] = mapped_column(Numeric(10, 4, asdecimal=False), default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class OptOut(Base):
    """Who must not be messaged again. subject_hash is a salted hash of the phone (scope 'phone') or of
    the AWB (scope 'shipment'); see OPT_OUT_SCOPE in app/config.py."""

    __tablename__ = "opt_outs"

    subject_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(16), default="phone")
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    source: Mapped[str] = mapped_column(String(32), default="customer_stop")


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(256), unique=True)
    role: Mapped[str] = mapped_column(String(16))  # agent | ops_head
    password_hash: Mapped[str] = mapped_column(String(256))
