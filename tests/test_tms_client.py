"""M2: pagination, rate limit, backoff and idempotency, run against the fake TMS under injected faults."""

from datetime import timedelta

import pytest

from app.tms import TMSRejected, TMSUnavailable, idempotency_key
from app.tms.client import RetryPolicy, parse_retry_after
from app.tms.ratelimit import SlidingWindowLimiter
from tests.conftest import FakeClock


def next_weekday(fake_tms, offset: int = 1) -> str:
    d = fake_tms.today + timedelta(days=offset)
    if d.weekday() == 6:  # the TMS rejects Sundays
        d += timedelta(days=1)
    return d.isoformat()


# ------------------------------------------------------------------ pagination

async def test_reads_every_page_until_next_page_is_null(make_client, fake_tms):
    client, transport, *_ = make_client()
    events = await client.list_ndrs()
    assert len(events) == 120
    assert len({e["ndr_id"] for e in events}) == 120
    assert transport.calls == 3  # 50 + 50 + 20


async def test_per_page_is_capped_at_50_even_if_more_is_asked(make_client):
    client, transport, *_ = make_client()
    events = [e async for e in client.iter_ndrs(per_page=500)]
    assert len(events) == 120 and transport.calls == 3


async def test_pagination_survives_a_500_mid_feed(make_client):
    client, transport, backoff, _ = make_client(faults=[None, "500"])  # page 2 fails once
    events = await client.list_ndrs()
    assert len(events) == 120
    assert transport.calls == 4
    assert len(backoff.sleeps) == 1


async def test_get_ndr_by_awb(make_client):
    client, *_ = make_client()
    ndr = await client.get_ndr_by_awb("DLVTEST100007")
    assert ndr is not None and ndr["ndr_id"] == "NDRTEST00007"
    assert await client.get_ndr_by_awb("NOPE") is None


# ------------------------------------------------------------------ retries / backoff

async def test_retries_5xx_with_increasing_backoff(make_client):
    client, transport, backoff, _ = make_client(faults=["500", "500", "500"])
    shipment = await client.get_shipment("DLVTEST100001")
    assert shipment["status"] == "NDR"
    assert transport.calls == 4
    s = backoff.sleeps
    assert len(s) == 3
    # equal jitter: attempt n waits in [base*2^n/2, base*2^n], so the ranges never overlap and waits grow
    assert 0.25 <= s[0] <= 0.5 <= s[1] <= 1.0 <= s[2] <= 2.0


def test_backoff_is_capped():
    policy = RetryPolicy(base_delay=0.5, max_delay=8.0)
    assert all(4.0 <= policy.backoff(n) <= 8.0 for n in range(5, 15))


async def test_gives_up_after_max_attempts(make_client):
    client, transport, *_ = make_client(faults=["500"] * 10, max_attempts=4)
    with pytest.raises(TMSUnavailable) as info:
        await client.get_shipment("DLVTEST100001")
    assert transport.calls == 4
    assert info.value.maybe_committed is False  # a GET cannot have changed anything


async def test_connect_errors_are_retried(make_client):
    client, transport, *_ = make_client(faults=["connect_error", "connect_error"])
    assert (await client.check_pincode("560038"))["serviceable"] is True
    assert transport.calls == 3


async def test_429_honours_retry_after(make_client):
    client, transport, backoff, limiter_clock = make_client(faults=["429"])
    await client.get_shipment("DLVTEST100001")
    assert transport.calls == 2
    assert limiter_clock.sleeps and limiter_clock.sleeps[0] == pytest.approx(1.0)  # Retry-After: 1
    assert backoff.sleeps == []  # a 429 waits for Retry-After, not the exponential backoff


def test_parse_retry_after():
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after(None) == 2.0
    assert parse_retry_after("garbage") == 2.0


async def test_4xx_is_never_retried(make_client, fake_tms):
    client, transport, *_ = make_client()
    with pytest.raises(TMSRejected) as info:
        await client.schedule_reattempt("DLVTEST100001", "2020-01-01", "evening", "", key="k-bad-date")
    assert info.value.code == "BAD_DATE"
    assert transport.calls == 1


async def test_unserviceable_pincode_rejected_on_address_write(make_client):
    client, *_ = make_client()
    with pytest.raises(TMSRejected) as info:
        await client.update_address("DLVTEST100002", line1="Flat 1", landmark="SBI ATM", city="Delhi",
                                    pincode="999999", key="k-addr")
    assert info.value.code == "NOT_SERVICEABLE"


async def test_pincode_check_reports_validity_and_coverage(make_client):
    client, *_ = make_client()
    assert await client.check_pincode("41102") == {"pincode": "41102", "valid": False, "serviceable": False}
    assert (await client.check_pincode("999999"))["serviceable"] is False


# ------------------------------------------------------------------ idempotency / exactly-once

async def test_writes_require_an_idempotency_key(make_client):
    client, *_ = make_client()
    with pytest.raises(ValueError):
        await client.schedule_reattempt("DLVTEST100001", "2026-12-22", "evening", "", key="")


async def test_idempotency_key_is_deterministic():
    assert idempotency_key("NDR1", "reattempt") == idempotency_key("NDR1", "reattempt") == "ndr:NDR1:reattempt:v1"
    assert idempotency_key("NDR1", "reattempt") != idempotency_key("NDR1", "rto")


async def test_lost_ack_with_500_still_books_exactly_once(make_client, fake_tms):
    """The TMS saves the booking but replies 500. The retry with the same key is replayed, not re-applied."""
    awb = "DLVTEST100003"
    client, transport, *_ = make_client(faults=["commit_then_500"])
    result = await client.schedule_reattempt(awb, next_weekday(fake_tms), "evening", "agent",
                                             key=idempotency_key("NDRTEST00003", "reattempt"))
    assert transport.calls == 2
    assert result.replayed is True
    assert result.data["status"] == "REATTEMPT_SCHEDULED"
    assert len(fake_tms.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_lost_ack_with_timeout_still_books_exactly_once(make_client, fake_tms):
    awb = "DLVTEST100004"
    client, transport, *_ = make_client(faults=["lost_ack", "500"])
    result = await client.schedule_reattempt(awb, next_weekday(fake_tms), "morning", "",
                                             key=idempotency_key("NDRTEST00004", "reattempt"))
    assert transport.calls == 3
    assert result.replayed is True
    assert len(fake_tms.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_exhausted_write_after_possible_commit_is_flagged_for_reconcile(make_client, fake_tms):
    awb = "DLVTEST100005"
    client, *_ = make_client(faults=["commit_then_500", "500", "500"], max_attempts=3)
    with pytest.raises(TMSUnavailable) as info:
        await client.schedule_reattempt(awb, next_weekday(fake_tms), "afternoon", "",
                                        key=idempotency_key("NDRTEST00005", "reattempt"))
    assert info.value.maybe_committed is True
    # It did land. The outbox (Day 3) reads the shipment before deciding anything else.
    assert len(fake_tms.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_new_key_would_double_book_which_is_why_keys_are_fixed(make_client, fake_tms):
    """Documents the sandbox behaviour that drives the design: a fresh key re-applies the write."""
    awb = "DLVTEST100006"
    client, *_ = make_client()
    day = next_weekday(fake_tms)
    await client.schedule_reattempt(awb, day, "evening", "", key="random-1")
    await client.schedule_reattempt(awb, day, "evening", "", key="random-2")
    assert len(fake_tms.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 2


async def test_same_key_different_body_replays_original(make_client, fake_tms):
    awb = "DLVTEST100008"
    client, *_ = make_client()
    key = idempotency_key("NDRTEST00008", "reattempt")
    first = await client.schedule_reattempt(awb, next_weekday(fake_tms), "evening", "", key=key)
    second = await client.schedule_reattempt(awb, next_weekday(fake_tms, 2), "morning", "", key=key)
    assert second.replayed is True
    assert second.data["next_attempt"] == first.data["next_attempt"]


# ------------------------------------------------------------------ rate limiter

async def test_limiter_never_exceeds_limit_in_any_window():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=0, clock=clock, sleep=clock.sleep)
    stamps = []
    for _ in range(95):
        await limiter.acquire("read")
        stamps.append(clock())
    for i, t in enumerate(stamps):
        assert sum(1 for u in stamps[i:] if u < t + 60) <= 30
    assert stamps[-1] - stamps[0] >= 180  # 95 requests need at least 3 full windows


async def test_reads_leave_a_reserve_for_writes():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, clock=clock, sleep=clock.sleep)
    for _ in range(25):
        await limiter.acquire("read")
    start = clock()
    for _ in range(5):
        await limiter.acquire("write")  # the 5 reserved slots are available at once
    assert clock() == start
    await limiter.acquire("read")  # a 26th read has to wait for the window to slide
    assert clock() >= start + 60


async def test_block_for_delays_next_acquire():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, clock=clock, sleep=clock.sleep)
    limiter.block_for(7)
    await limiter.acquire("write")
    assert clock.now >= 1007


async def test_pacing_bounds_every_wait_and_keeps_the_hard_cap():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, burst=6, clock=clock, sleep=clock.sleep)
    stamps, waits = [], []
    for _ in range(40):  # a burst of 40 reads, far above the 6-per-12-s pace
        before = clock()
        await limiter.acquire("read")
        stamps.append(clock())
        waits.append(clock() - before)
    assert max(waits) <= 12.01  # without pacing, the 26th read would wait ~60 s
    for i, t in enumerate(stamps):
        assert sum(1 for u in stamps[i:] if u < t + 60) <= 25  # the read cap still holds
        assert sum(1 for u in stamps[i:] if u < t + 12) <= 6


async def test_writes_are_not_paced():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, burst=6, clock=clock, sleep=clock.sleep)
    start = clock()
    for _ in range(10):
        await limiter.acquire("write")
    assert clock() == start


async def test_pacing_never_lets_the_poller_slow_a_customer_read():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, burst=6, clock=clock, sleep=clock.sleep)
    for _ in range(6):
        await limiter.acquire("background")  # a sweep uses its whole burst
    start = clock()
    for _ in range(6):
        await limiter.acquire("read")  # a customer's reads still go at once
    assert clock() == start


async def test_without_pacing_nothing_is_kept_per_priority():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, clock=clock, sleep=clock.sleep)
    for _ in range(200):
        await limiter.acquire("read")
        await limiter.acquire("background")
    assert all(len(q) == 0 for q in limiter._paced.values())  # no unbounded growth when burst is off
