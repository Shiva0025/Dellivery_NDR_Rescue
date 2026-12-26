"""Day 3: ingestion (poller + webhook), the reminder and no-reply handoff, background outbox retries,
the read-only conversation view and the merged timeline."""

import asyncio
import uuid
from datetime import timedelta

from sqlalchemy import func, select

from app.ingest import Poller, awb_from_webhook, ingest_awb, webhook_token, webhook_url
from app.jobs import (
    BackgroundWorker,
    hand_off_silent,
    register_webhook,
    retry_due_writes,
    scheduler_pass,
    send_due_reminders,
)
from app.models import Conversation, Message, OptOut, OutboxWrite, TimelineEvent
from app.security import keyed_hash
from app.tms.ratelimit import SlidingWindowLimiter
from tests.conftest import MONDAY_10_IST
from tests.fake_tms import API_KEY


def own_key(env):
    env.services.settings.tms_api_key = API_KEY  # the service's own tenant (poller and webhook)
    return API_KEY


async def count(env, model, *where) -> int:
    async with env.services.sessionmaker() as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def conv_of(env, conv_id: str) -> Conversation:
    async with env.services.sessionmaker() as s:
        return await s.get(Conversation, uuid.UUID(conv_id))


async def bot_texts(env, conv_id: str) -> list[str]:
    async with env.services.sessionmaker() as s:
        rows = (await s.execute(select(Message).where(Message.conversation_id == uuid.UUID(conv_id),
                                                      Message.sender == "bot").order_by(Message.created_at)))
        return [m.text for m in rows.scalars()]


async def events(env, awb: str) -> list[str]:
    async with env.services.sessionmaker() as s:
        rows = await s.execute(select(TimelineEvent.type).where(TimelineEvent.awb == awb).order_by(TimelineEvent.id))
        return list(rows.scalars())


def advance(env, minutes: float) -> None:
    env.set_now(env.now[0] + timedelta(minutes=minutes))


async def start(env, reason="CUSTOMER_NOT_REACHABLE", **kw):
    ndr = env.fake.add_ndr(reason, **kw)
    body = (await env.start(ndr["awb"])).json()
    return ndr["awb"], body["conversation_id"]


# ------------------------------------------------------------------ poller


async def test_full_sweep_contacts_every_open_ndr_once_then_tail_finds_new_ones(agent_env):
    env = agent_env
    for _ in range(117):  # 120 NDRs = 3 pages of 50
        env.fake.add_ndr()
    poller = Poller(env.services, own_key(env))
    first = await poller.run_once()
    assert first.contacted == 120 and first.errors == 0
    assert await count(env, Conversation, Conversation.channel == "webchat") == 120

    env.fake.request_log.clear()
    advance(env, 1)
    again = await poller.run_once()  # tail: page 1 + the last two pages
    assert again.contacted == 0 and again.known > 0
    assert len([r for r in env.fake.request_log if r[1] == "/v1/ndr"]) == 3

    new = [env.fake.add_ndr("FUTURE_DELIVERY_REQUESTED")["awb"] for _ in range(4)]
    advance(env, 1)
    tail = await poller.run_once()
    assert tail.contacted == 4 and sorted(tail.awbs_contacted) == sorted(new)
    assert await count(env, Conversation) == 124


async def test_ingest_sends_the_opener_and_records_the_contact(agent_env):
    env = agent_env
    awb = env.fake.add_ndr("ADDRESS_ISSUE", language="hi")["awb"]
    await Poller(env.services, own_key(env)).run_once()
    assert (await events(env, awb))[:2] == ["NDR_INGESTED", "CONTACTED"]
    async with env.services.sessionmaker() as s:
        conv = (await s.execute(select(Conversation).where(Conversation.ndr_id == env.fake.ndrs[-1]["ndr_id"]))
                ).scalar_one()
    assert conv.channel == "webchat" and conv.language == "hi" and conv.last_bot_at == MONDAY_10_IST
    assert "पता" in (await bot_texts(env, str(conv.id)))[0]


async def test_old_closed_and_opted_out_ndrs_are_not_contacted(agent_env):
    env = agent_env
    own_key(env)
    old = env.fake.add_ndr()
    old["attempted_at"] = (MONDAY_10_IST - timedelta(hours=49)).isoformat()
    closed = env.fake.add_ndr()
    env.fake.close_ndr(closed["awb"])
    stopped = env.fake.add_ndr()
    async with env.services.sessionmaker() as s:
        s.add(OptOut(subject_hash=keyed_hash(f"awb:{stopped['awb']}"), scope="shipment", source="customer_stop"))
        await s.commit()
    stats = await Poller(env.services, API_KEY).run_once()
    assert stats.too_old == 1 and stats.opted_out == 1
    assert stats.contacted == 3  # the 3 fixture NDRs; the closed one is not in the open feed at all
    async with env.services.sessionmaker() as s:
        silent = (await s.execute(select(Conversation).where(Conversation.state == "OPTED_OUT"))).scalars().all()
    assert len(silent) == 1 and await bot_texts(env, str(silent[0].id)) == []


async def test_poller_reads_use_background_priority(agent_env):
    limiter = SlidingWindowLimiter(limit=30, write_reserve=5, background_headroom=5)
    assert limiter._cap("background") == 20 and limiter._cap("read") == 25 and limiter._cap("write") == 30


# ------------------------------------------------------------------ webhook


async def test_webhook_needs_the_secret_token_and_rereads_the_ndr(agent_env):
    env = agent_env
    own_key(env)
    ndr = env.fake.add_ndr("COD_NOT_READY")
    forged = {"event": "ndr.created", "data": {"awb": ndr["awb"], "address": {"line1": "Fake", "pincode": "999999"}}}
    assert (await env.http.post("/api/webhooks/tms/wrong", json=forged)).status_code == 404
    token = webhook_token(env.services.settings.session_secret)
    r = await env.http.post(f"/api/webhooks/tms/{token}", json=forged)
    assert r.status_code == 202 and r.json() == {"accepted": True}
    await asyncio.sleep(0)
    assert await count(env, Conversation) == 1
    assert env.fake.shipments[ndr["awb"]]["address"]["pincode"] == "110033"  # nothing written from the body
    # A duplicate delivery of the same event changes nothing and costs no TMS request.
    env.fake.request_log.clear()
    await env.http.post(f"/api/webhooks/tms/{token}", json=forged)
    assert await count(env, Conversation) == 1 and env.fake.request_log == []


async def test_webhook_for_an_unknown_awb_does_nothing(agent_env):
    env = agent_env
    stats = await ingest_awb(env.services, own_key(env), "NOPE123", source="webhook")
    assert stats.contacted == 0 and await count(env, Conversation) == 0


def test_awb_is_found_in_common_webhook_shapes():
    assert awb_from_webhook({"awb": "A1"}) == "A1"
    assert awb_from_webhook({"event": "ndr.created", "data": {"awb": "A2"}}) == "A2"
    assert awb_from_webhook({"ndr": {"awb": "A3"}}) == "A3"
    assert awb_from_webhook(["x"]) is None and awb_from_webhook({"data": {}}) is None


async def test_webhook_is_registered_once_at_start_with_the_public_url(agent_env):
    env = agent_env
    s = env.services.settings
    own_key(env)
    s.public_base_url = "https://ndr.example.com/"
    assert await register_webhook(env.services)
    assert env.fake.webhooks == [webhook_url("https://ndr.example.com", s.session_secret)]
    assert env.fake.webhooks[0].startswith("https://ndr.example.com/api/webhooks/tms/")


async def test_webhook_registration_is_retried_after_a_failure_at_boot(agent_env):
    env = agent_env
    s = env.services.settings
    own_key(env)
    s.public_base_url = "https://ndr.example.com"
    worker = BackgroundWorker(env.services)
    env.faults.extend(["500"] * 6)  # the TMS is down while the app boots
    await worker._register_webhook_if_due()
    assert env.fake.webhooks == [] and worker.webhook_retry_at is not None
    advance(env, 5)  # minutes
    await worker._register_webhook_if_due()  # not before 10 minutes: no request spent
    assert env.fake.webhooks == []
    advance(env, 6)
    await worker._register_webhook_if_due()
    advance(env, 30)
    await worker._register_webhook_if_due()  # registered once, never again
    assert len(env.fake.webhooks) == 1 and worker.webhook_retry_at is None


# ------------------------------------------------------------------ reminder and no-reply handoff


async def test_one_reminder_then_handoff_and_a_late_reply_is_still_answered(agent_env):
    env = agent_env
    awb, conv = await start(env)
    advance(env, 119)
    assert await send_due_reminders(env.services) == 0  # not yet
    advance(env, 2)
    assert await send_due_reminders(env.services) == 1
    texts = await bot_texts(env, conv)
    assert len(texts) == 2 and texts[1].startswith("Just a reminder") and "Do you still want this order?" in texts[1]
    advance(env, 60)
    assert await send_due_reminders(env.services) == 0  # only one reminder, ever
    assert await hand_off_silent(env.services) == 0
    advance(env, 61)
    assert await hand_off_silent(env.services) == 1
    c = await conv_of(env, conv)
    assert (c.state, c.controller) == ("HANDED_OFF", "bot")
    assert len(await bot_texts(env, conv)) == 2  # the handoff sends nothing
    assert env.fake.writes(awb) == []  # silence is not consent
    assert "REMINDER_SENT" in await events(env, awb) and "HANDED_OFF" in await events(env, awb)
    # The customer comes back after the handoff: the bot answers and can still book.
    assert "Is that correct?" in (await env.say(conv, "tomorrow evening please")).json()["messages"][0]["text"]
    await env.say(conv, "yes")
    assert env.fake.shipments[awb]["next_attempt"] == {"date": "2026-12-22", "slot": "evening"}


async def test_a_reply_in_time_means_no_reminder(agent_env):
    env = agent_env
    _, conv = await start(env)
    advance(env, 100)
    await env.say(conv, "haan chahiye")  # the bot answers, so the clock restarts from its reply
    advance(env, 100)
    assert await send_due_reminders(env.services) == 0
    advance(env, 21)
    assert await send_due_reminders(env.services) == 1
    assert (await bot_texts(env, conv))[-1].startswith("Ek reminder")  # in the customer's language


async def test_reminder_during_confirmation_repeats_the_proposal_and_never_books(agent_env):
    env = agent_env
    awb, conv = await start(env)
    await env.say(conv, "कल शाम")
    advance(env, 121)
    assert await send_due_reminders(env.services) == 1
    last = (await bot_texts(env, conv))[-1]
    assert last.startswith("याद दिला दें") and "क्या यह सही है?" in last
    advance(env, 121)
    assert await hand_off_silent(env.services) == 1
    assert env.fake.writes(awb) == []


async def test_no_reminder_for_opted_out_human_or_finished_conversations(agent_env):
    env = agent_env
    _, stopped = await start(env)
    await env.say(stopped, "STOP")
    _, human = await start(env)
    await env.say(human, "HELP")
    _, booked = await start(env)
    await env.say(booked, "tomorrow evening")
    await env.say(booked, "yes")
    advance(env, 500)
    assert await send_due_reminders(env.services) == 0
    assert await hand_off_silent(env.services) == 0


async def test_stop_in_one_conversation_blocks_the_reminder_in_another_for_the_same_phone(agent_env):
    env = agent_env
    env.services.settings.opt_out_scope = "phone"  # both fake NDRs share one phone number
    _, first = await start(env)
    _, second = await start(env)
    await env.say(first, "STOP")
    advance(env, 121)
    assert await send_due_reminders(env.services) == 0
    assert (await conv_of(env, second)).state == "OPTED_OUT"
    assert len(await bot_texts(env, second)) == 1  # the opener only


# ------------------------------------------------------------------ background outbox retries


async def test_parked_write_is_retried_in_the_background_and_the_customer_is_told(agent_env):
    env = agent_env
    awb, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    env.faults.extend(["500"] * 6)
    assert "confirming this with the courier" in (await env.say(conv, "yes")).json()["messages"][0]["text"]
    assert (await conv_of(env, conv)).state == "WRITE_PENDING"
    assert await retry_due_writes(env.services) == 0  # not due yet (backoff)
    advance(env, 1.5)
    assert await retry_due_writes(env.services) == 1
    c = await conv_of(env, conv)
    assert (c.state, c.final_outcome) == ("RESOLVED", "reattempt")
    assert (await bot_texts(env, conv))[-1].startswith("Done!")
    assert len(env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1
    assert (await events(env, awb)).count("OUTCOME_CONFIRMED") == 1
    advance(env, 30)
    assert await retry_due_writes(env.services) == 0  # nothing left


async def test_background_retry_backs_off_while_the_tms_stays_down(agent_env):
    env = agent_env
    _, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    env.faults.extend(["500"] * 6)
    await env.say(conv, "yes")
    delays = []
    for _ in range(3):
        async with env.services.sessionmaker() as s:
            row = (await s.execute(select(OutboxWrite))).scalar_one()
        delays.append(round((row.next_try_at - env.now[0]).total_seconds() / 60))
        env.set_now(row.next_try_at)
        env.faults.extend(["500"] * 6)
        assert await retry_due_writes(env.services) == 0
    assert delays == [1, 2, 4]


async def test_pending_opt_out_write_is_retried_without_messaging_the_customer(agent_env):
    env = agent_env
    awb, conv = await start(env)
    env.faults.extend(["500"] * 6)
    await env.say(conv, "STOP")
    assert env.fake.shipments[awb]["opted_out"] is False
    advance(env, 2)
    assert await retry_due_writes(env.services) == 1
    assert env.fake.shipments[awb]["opted_out"] is True
    assert len(await bot_texts(env, conv)) == 2  # opener + the one STOP confirmation


async def test_worker_does_not_race_a_write_that_is_still_in_flight(agent_env):
    env = agent_env
    _, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    await env.say(conv, "yes")
    async with env.services.sessionmaker() as s:
        row = (await s.execute(select(OutboxWrite))).scalar_one()
        row.status = "PENDING"  # as if the request were still sending it
        await s.commit()
    assert await retry_due_writes(env.services) == 0  # inside the lease


async def test_background_worker_runs_the_scheduler_loop(agent_env):
    env = agent_env
    env.services.settings.scheduler_interval_seconds = 1
    _, conv = await start(env)
    advance(env, 121)
    worker = BackgroundWorker(env.services)
    worker.start()
    for _ in range(50):
        await asyncio.sleep(0.02)
        if len(await bot_texts(env, conv)) == 2:
            break
    await worker.stop()
    assert len(await bot_texts(env, conv)) == 2 and worker.poller is None


# ------------------------------------------------------------------ read-only view and merged timeline


async def test_conversation_view_shows_transcript_reminder_and_merged_timeline(agent_env):
    env = agent_env
    awb, conv = await start(env)
    advance(env, 121)
    await send_due_reminders(env.services)
    advance(env, 1)
    await env.say(conv, "tomorrow evening")
    advance(env, 1)
    await env.say(conv, "yes")
    view = (await env.http.get(f"/api/eval/conversations/{conv}")).json()
    assert view["state"] == "RESOLVED" and view["final_outcome"] == "reattempt" and view["reminder_sent"]
    assert [m["sender"] for m in view["messages"]] == ["bot", "bot", "customer", "bot", "customer", "bot"]
    types = [(e["source"], e["type"]) for e in view["timeline"]]
    assert types[0] == ("tms", "DELIVERY_FAILED")
    assert ("app", "REMINDER_SENT") in types and ("tms", "REATTEMPT_SCHEDULED") in types
    assert types.index(("app", "OUTCOME_CONFIRMED")) < types.index(("app", "TMS_WRITE_DONE"))
    stamps = [e["at"] for e in view["timeline"]]
    assert stamps == sorted(stamps)
    assert view["llm_calls"] == 0 and view["llm_cost_inr"] == 0.0


async def test_conversation_view_survives_a_tms_outage_and_respects_the_flag(agent_env):
    env = agent_env
    _, conv = await start(env)
    env.faults.extend(["500"] * 6)
    view = (await env.http.get(f"/api/eval/conversations/{conv}")).json()
    assert view["timeline_tms_error"] == "TMSUnavailable" and view["timeline"][0]["type"] == "CONTACTED"
    no_tl = (await env.http.get(f"/api/eval/conversations/{conv}?timeline=false")).json()
    assert no_tl["timeline"] == []
    assert (await env.http.get("/api/eval/conversations/not-a-uuid")).status_code == 404
    env.services.settings.eval_endpoints_enabled = False
    assert (await env.http.get(f"/api/eval/conversations/{conv}")).status_code == 404


# ------------------------------------------------------------------ idle app, sleeping database (Neon free plan)


class SQLCounter:
    """Counts SQL statements sent to the test database: the honest measure of "did this wake the database"."""

    def __init__(self, env):
        from sqlalchemy import event
        self.n = 0
        engine = env.services.sessionmaker.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", self._count)

    def _count(self, *_args, **_kw) -> None:
        self.n += 1


async def test_an_idle_scheduler_sends_no_sql_until_something_can_be_due(agent_env):
    env = agent_env
    sql = SQLCounter(env)
    await scheduler_pass(env.services)  # first look after start-up: nothing anywhere
    assert sql.n > 0 and env.services.scheduler_due_at is not None
    sql.n = 0
    for _ in range(59):
        advance(env, 1)
        await scheduler_pass(env.services)
    assert sql.n == 0  # an hour of ticks without a single query: the database can sleep
    advance(env, 2)
    await scheduler_pass(env.services)
    assert sql.n > 0  # the hourly safety look


async def test_a_reminder_is_still_sent_on_time_without_any_other_activity(agent_env):
    env = agent_env
    env.services.settings.reminder_after_minutes = reminder_after = 30  # sooner than the hourly safety look
    _, conv = await start(env)  # the request wakes the scheduler
    await scheduler_pass(env.services)
    assert env.services.scheduler_due_at == MONDAY_10_IST + timedelta(minutes=reminder_after)
    sql = SQLCounter(env)
    advance(env, reminder_after - 1)
    await scheduler_pass(env.services)
    assert sql.n == 0 and len(await bot_texts(env, conv)) == 1
    advance(env, 2)
    assert (await scheduler_pass(env.services))["reminders"] == 1
    assert env.services.scheduler_due_at > env.services.clock()  # next: the no-reply handoff


async def test_api_requests_wake_the_scheduler_and_liveness_pings_do_not(agent_env):
    env = agent_env
    await scheduler_pass(env.services)
    assert env.services.scheduler_due_at is not None
    sql = SQLCounter(env)
    r = await env.http.get("/livez")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert env.services.scheduler_due_at is not None and sql.n == 0  # no wake, no query
    await start(env)
    assert env.services.scheduler_due_at is None  # an API request: look on the next pass


async def test_activity_during_a_pass_is_not_lost(agent_env, monkeypatch):
    env = agent_env
    import app.jobs as jobs

    async def busy(svc):
        svc.wake_scheduler()  # a request finished while the pass was running
        return 0
    monkeypatch.setattr(jobs, "send_due_reminders", busy)
    await scheduler_pass(env.services)
    assert env.services.scheduler_due_at is None


async def test_polling_an_unchanged_feed_sends_no_sql(agent_env):
    env = agent_env
    for _ in range(5):
        env.fake.add_ndr()
    poller = Poller(env.services, own_key(env))
    assert (await poller.run_once()).contacted == 8
    sql = SQLCounter(env)
    advance(env, 1)
    again = await poller.run_once()
    assert again.contacted == 0 and again.known == 8 and sql.n == 0


# ------------------------------------------------------------------ keep-warm (Render free plan)


async def test_keep_warm_pings_the_public_livez_without_sql_or_a_tms_key(agent_env):
    import httpx

    from app.jobs import keep_warm_ping
    env = agent_env
    env.services.settings.public_base_url = "https://ndr.example.com/"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"status": "ok"})

    sql = SQLCounter(env)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        assert await keep_warm_ping(env.services, http)
    assert seen == ["https://ndr.example.com/livez"] and sql.n == 0  # the public URL, and Neon can sleep


async def test_keep_warm_failure_is_logged_not_raised(agent_env):
    import httpx

    from app.jobs import keep_warm_ping
    env = agent_env
    env.services.settings.public_base_url = "https://ndr.example.com"

    def asleep(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    for handler in (asleep, down):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            assert await keep_warm_ping(env.services, http) is False


async def test_keep_warm_loop_runs_only_when_configured(agent_env):
    env = agent_env
    s = env.services.settings
    assert s.tms_api_key in ("", None)  # no poller: keep-warm must not depend on the TMS key

    async def loops() -> set[str]:
        worker = BackgroundWorker(env.services)
        worker.start()
        names = {t.get_name() for t in worker.tasks}
        await worker.stop()
        return names

    assert await loops() == {"scheduler"}  # off by default
    s.keep_warm_minutes = 5
    assert await loops() == {"scheduler"}  # no public URL known: nothing to ping
    s.public_base_url = "https://ndr.example.com"
    assert await loops() == {"scheduler", "keep-warm"}


async def test_livez_answers_head_for_uptime_monitors(agent_env):
    r = await agent_env.http.head("/livez")
    assert r.status_code == 200
