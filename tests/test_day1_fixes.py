"""Regression tests for the bugs found when reviewing the Day 1 code."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import Base, make_engine
from app.logging_setup import PIIMaskingFormatter, mask_pii
from app.models import NDR, Conversation, LLMCall, OutboxWrite, Tenant
from app.tms import TMSClient, TMSUnavailable
from app.tms.ratelimit import SlidingWindowLimiter
from tests.fake_tms import API_KEY


@pytest.fixture
async def session(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'fix.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        s.add(Tenant(id="t1", name="t", tms_api_key_enc=b"x"))
        await s.flush()  # no relationship() in the models, so parents are flushed before children
        s.add(NDR(ndr_id="N1", awb="A1", tenant_id="t1", brand="b", reason_code="r",
                  attempted_at=datetime(2026, 12, 21, tzinfo=UTC)))
        await s.commit()
        yield s
    await engine.dispose()


async def test_awb_is_escaped_in_the_url_path():
    sent: list[bytes] = []

    class Recorder(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            sent.append(request.url.raw_path)
            return httpx.Response(200, json={})

    http = httpx.AsyncClient(transport=Recorder(), base_url="http://x")
    client = TMSClient(API_KEY, http=http, limiter=SlidingWindowLimiter(limit=100))
    await client.get_shipment("../ndr")
    await client.schedule_reattempt("a/b?c", "2026-12-22", "evening", "", key="k")
    # Unescaped, "../ndr" would be normalised to /v1/ndr and hit a different endpoint.
    assert sent == [b"/v1/shipments/..%2Fndr", b"/v1/shipments/a%2Fb%3Fc/reattempt"]


async def test_malformed_pincode_is_answered_without_a_call(make_client):
    client, transport, *_ = make_client()
    assert await client.check_pincode("12/../x") == {"pincode": "12/../x", "valid": False, "serviceable": False}
    assert await client.check_pincode("41102") == {"pincode": "41102", "valid": False, "serviceable": False}
    assert transport.calls == 0


async def test_connect_timeout_on_a_write_is_not_maybe_committed(fake_tms):
    class ConnectTimeoutTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ConnectTimeout("no route", request=request)

    async def no_sleep(_):
        return None

    http = httpx.AsyncClient(transport=ConnectTimeoutTransport(), base_url="http://x")
    client = TMSClient(API_KEY, http=http, limiter=SlidingWindowLimiter(limit=100), sleep=no_sleep)
    with pytest.raises(TMSUnavailable) as info:
        await client.schedule_reattempt("A1", "2026-12-22", "evening", "", key="k1")
    assert info.value.maybe_committed is False


def test_shared_limiter_works_across_event_loops():
    limiter = SlidingWindowLimiter(limit=5, write_reserve=1)
    asyncio.run(limiter.acquire("write"))
    asyncio.run(limiter.acquire("write"))  # an asyncio.Lock created in the first loop would fail here
    assert len(limiter._stamps) == 2


async def test_pagination_cap_follows_a_growing_total(make_client, fake_tms):
    client, *_ = make_client()
    seen = 0
    async for _ in client.iter_ndrs():
        seen += 1
        if seen == 50:  # new NDRs arrive while we paginate
            for _ in range(100):
                fake_tms.add_ndr()
    assert seen == 220


def test_awb_digits_are_not_masked_as_phone_or_pincode():
    assert mask_pii("awb DLV7123456789 and DLV560038X") == "awb DLV7123456789 and DLV560038X"
    assert mask_pii("call 7123456789") == "call <PHONE>"
    assert mask_pii("पिनकोड 560038") == "पिनकोड <PIN>"


def test_formatter_masks_tracebacks():
    try:
        raise ValueError("bad phone 9876543210")
    except ValueError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    out = PIIMaskingFormatter("%(message)s").format(record)
    assert "9876543210" not in out and "<PHONE>" in out


def test_uvicorn_loggers_go_through_the_masking_handler():
    from app.logging_setup import configure_logging

    configure_logging()
    assert logging.getLogger("uvicorn.access").handlers == []
    assert logging.getLogger("uvicorn.access").propagate is True


async def test_datetimes_come_back_timezone_aware_from_sqlite(session):
    ndr = (await session.execute(select(NDR))).scalar_one()
    session.expire_all()
    ndr = (await session.execute(select(NDR))).scalar_one()
    assert ndr.attempted_at.tzinfo is not None
    assert ndr.attempted_at == datetime(2026, 12, 21, tzinfo=UTC)


async def test_naive_datetimes_are_refused(session):
    session.add(Conversation(ndr_id="N1", opened_at=datetime(2026, 12, 21)))
    with pytest.raises(Exception, match="naive datetime"):
        await session.commit()
    await session.rollback()


async def test_llm_cost_is_a_float(session):
    conv = Conversation(ndr_id="N1")
    session.add(conv)
    await session.flush()
    session.add(LLMCall(conversation_id=conv.id, model="m", cost_inr=0.1234))
    await session.commit()
    session.expire_all()
    row = (await session.execute(select(LLMCall))).scalar_one()
    assert isinstance(row.cost_inr, float)


async def test_outbox_allows_an_opt_out_after_an_outcome_but_not_two_outcomes(session):
    session.add(OutboxWrite(ndr_id="N1", kind="outcome", action="reattempt", idempotency_key="k1"))
    session.add(OutboxWrite(ndr_id="N1", kind="optout", action="opt_out", idempotency_key="k2"))
    await session.commit()
    session.add(OutboxWrite(ndr_id="N1", kind="outcome", action="rto", idempotency_key="k3"))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_two_conversations_may_exist_for_one_ndr(session):
    session.add_all([Conversation(id=uuid.uuid4(), ndr_id="N1"), Conversation(id=uuid.uuid4(), ndr_id="N1")])
    await session.commit()
