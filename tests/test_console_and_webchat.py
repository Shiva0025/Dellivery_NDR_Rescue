"""Day 4: ops console (logins, queue, takeover, agent replies, manual outcomes, metrics, live updates,
demo seeding) and the customer web chat."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.agent.templates import agent_text_violation, violates_policy
from app.auth import COOKIE, ensure_users, hash_password, make_session, read_session, verify_password
from app.events import feed, sse_stream
from app.jobs import retry_due_writes
from app.models import Conversation, Message, TimelineEvent
from app.security import chat_token
from tests.fake_tms import API_KEY

AGENT = ("agent@ndr.demo", "agent-demo-2026")
AGENT2 = ("agent2@ndr.demo", "second-agent-pass")
LEAD = ("lead@ndr.demo", "lead-demo-2026")


@pytest.fixture
async def env(agent_env):
    agent_env.services.settings.console_users += f",{AGENT2[0]}:{AGENT2[1]}:agent"
    await ensure_users(agent_env.services)
    return agent_env


async def login(env, who) -> dict[str, str]:
    env.http.cookies.clear()
    r = await env.http.post("/api/console/login", json={"email": who[0], "password": who[1]})
    assert r.status_code == 200, r.text
    cookie = r.cookies.get(COOKIE)
    env.http.cookies.clear()  # every request below carries its own user's cookie
    return {"Cookie": f"{COOKIE}={cookie}"}


async def start(env, reason="CUSTOMER_NOT_REACHABLE"):
    ndr = env.fake.add_ndr(reason)
    body = (await env.start(ndr["awb"])).json()
    return ndr["awb"], body["conversation_id"]


async def post(env, path, who, body=None):
    return await env.http.post(f"/api/console{path}", json=body, headers=who)


async def conv_of(env, conv_id) -> Conversation:
    async with env.services.sessionmaker() as s:
        import uuid
        return await s.get(Conversation, uuid.UUID(conv_id))


async def timeline(env, awb) -> list[tuple[str, str]]:
    async with env.services.sessionmaker() as s:
        q = select(TimelineEvent).where(TimelineEvent.awb == awb).order_by(TimelineEvent.id)
        rows = (await s.execute(q)).scalars()
        return [(r.type, r.actor) for r in rows]


# ------------------------------------------------------------------ logins and roles


def test_passwords_are_salted_scrypt_and_sessions_are_signed_and_expire():
    h1, h2 = hash_password("pw-1"), hash_password("pw-1")
    assert h1 != h2 and h1.startswith("scrypt$") and verify_password("pw-1", h1) and not verify_password("pw-2", h1)
    from app.auth import SessionUser
    token = make_session("s3cret", SessionUser("u1", "a@x", "agent"), now=1000)
    assert read_session("s3cret", token, now=1001).email == "a@x"
    assert read_session("other", token, now=1001) is None  # wrong key
    payload, sig = token.rsplit(".", 1)
    assert read_session("s3cret", payload[:-2] + "xx." + sig, now=1001) is None  # edited
    assert read_session("s3cret", token, now=1000 + 13 * 3600) is None  # expired


async def test_console_needs_a_login_and_seeding_needs_the_ops_head(env):
    assert (await env.http.get("/api/console/conversations")).status_code == 401
    assert (await env.http.get("/api/console/stream")).status_code == 401
    bad = await env.http.post("/api/console/login", json={"email": AGENT[0], "password": "nope"})
    assert bad.status_code == 401
    agent = await login(env, AGENT)
    assert (await env.http.get("/api/console/me", headers=agent)).json() == {"email": AGENT[0], "role": "agent"}
    assert (await post(env, "/seed", agent, {"count": 1})).status_code == 403
    lead = await login(env, LEAD)
    assert (await env.http.get("/api/console/me", headers=lead)).json()["role"] == "ops_head"


async def test_users_are_created_once_and_updated_from_config(env):
    assert await ensure_users(env.services) == 0  # already there, unchanged
    env.services.settings.console_users = "agent@ndr.demo:new-pass:agent"
    assert await ensure_users(env.services) == 1
    r = await env.http.post("/api/console/login", json={"email": AGENT[0], "password": "new-pass"})
    assert r.status_code == 200


# ------------------------------------------------------------------ queue and detail


async def test_queue_has_one_row_per_ndr_with_counts_and_filters(env):
    agent = await login(env, AGENT)
    awb1, _ = await start(env)
    awb2, _ = await start(env, "ADDRESS_ISSUE")
    await env.start(awb1)  # a repeated start supersedes the first conversation on that NDR
    data = (await env.http.get("/api/console/conversations", headers=agent)).json()
    assert sorted(r["awb"] for r in data["rows"]) == sorted([awb1, awb2])
    assert data["counts"]["active"] == 2 and all(r["queue"] == "active" for r in data["rows"])
    only = (await env.http.get(f"/api/console/conversations?q={awb2[-4:]}", headers=agent)).json()["rows"]
    assert [r["awb"] for r in only] == [awb2]
    by_reason = (await env.http.get("/api/console/conversations?reason=ADDRESS_ISSUE", headers=agent)).json()["rows"]
    assert [r["awb"] for r in by_reason] == [awb2]
    assert (await env.http.get("/api/console/conversations?queue=resolved", headers=agent)).json()["rows"] == []


async def test_detail_masks_the_phone_and_merges_the_timeline(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    d = (await env.http.get(f"/api/console/conversations/{conv}", headers=agent)).json()
    assert d["shipment"]["awb"] == awb and d["shipment"]["phone"] == "******0000"
    assert "9000000000" not in str(d)
    assert [m["sender"] for m in d["messages"]] == ["bot"]
    assert {e["source"] for e in d["timeline"]} == {"app", "tms"}
    local = (await env.http.get(f"/api/console/conversations/{conv}?tms=0", headers=agent)).json()
    assert {e["source"] for e in local["timeline"]} == {"app"}  # live refreshes spend no TMS request
    assert d["chat_url"] == f"/chat/{chat_token(env.services.settings.session_secret, conv)}"


# ------------------------------------------------------------------ takeover, release, agent replies


async def test_takeover_silences_the_bot_and_release_hands_back(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    assert (await post(env, f"/conversations/{conv}/takeover", agent)).status_code == 200
    c = await conv_of(env, conv)
    assert (c.controller, c.state) == ("human", "OPENED")  # the state is left alone
    assert (await env.say(conv, "tomorrow evening")).json()["messages"] == []  # the bot stays quiet
    hello = await post(env, f"/conversations/{conv}/reply", agent, {"text": "Hi, I'm Asha from support."})
    assert hello.status_code == 200
    blocked = await post(env, f"/conversations/{conv}/reply", agent, {"text": "Don't worry, I will refund you."})
    assert blocked.status_code == 422 and "refund" in blocked.json()["detail"]
    assert (await post(env, f"/conversations/{conv}/release", agent)).status_code == 200
    assert (await conv_of(env, conv)).controller == "bot"
    assert (await env.say(conv, "tomorrow evening")).json()["messages"]  # the bot answers again
    types = [t for t, _ in await timeline(env, awb)]
    assert "TAKEN_OVER" in types and "AGENT_MESSAGE" in types and "RELEASED" in types
    async with env.services.sessionmaker() as s:
        texts = (await s.execute(select(Message.text).where(Message.sender == "agent"))).scalars().all()
    assert texts == ["Hi, I'm Asha from support."]  # the blocked promise was never stored


async def test_only_the_assigned_agent_or_the_ops_head_can_act(env):
    agent, other, lead = await login(env, AGENT), await login(env, AGENT2), await login(env, LEAD)
    _, conv = await start(env)
    assert (await post(env, f"/conversations/{conv}/reply", agent, {"text": "hello"})).status_code == 409  # not taken
    await post(env, f"/conversations/{conv}/takeover", agent)
    assert (await post(env, f"/conversations/{conv}/takeover", other)).status_code == 409
    assert (await post(env, f"/conversations/{conv}/reply", other, {"text": "hello"})).status_code == 409
    assert (await post(env, f"/conversations/{conv}/release", other)).status_code == 409
    assert (await post(env, f"/conversations/{conv}/reply", lead, {"text": "Ops head here."})).status_code == 200


async def test_release_after_a_handoff_resumes_the_dialogue(env):
    agent = await login(env, AGENT)
    _, conv = await start(env)
    await env.say(conv, "I want to talk to a human")
    c = await conv_of(env, conv)
    assert (c.state, c.controller) == ("HANDED_OFF", "human")
    rows = (await env.http.get("/api/console/conversations?queue=needs_agent", headers=agent)).json()["rows"]
    assert [r["id"] for r in rows] == [conv]
    await post(env, f"/conversations/{conv}/takeover", agent)
    await post(env, f"/conversations/{conv}/release", agent)
    c = await conv_of(env, conv)
    assert (c.state, c.controller, c.unclear_count) == ("COLLECTING", "bot", 0)
    assert (await env.say(conv, "tomorrow evening")).json()["messages"]


async def test_no_agent_message_after_stop_even_during_a_takeover(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await post(env, f"/conversations/{conv}/takeover", agent)
    await env.say(conv, "STOP")  # STOP is honoured while an agent holds the conversation
    assert (await conv_of(env, conv)).state == "OPTED_OUT"
    r = await post(env, f"/conversations/{conv}/reply", agent, {"text": "Sorry to bother you, one last thing"})
    assert r.status_code == 409 and "STOP" in r.json()["detail"]
    book = await post(env, f"/conversations/{conv}/action", agent,
                      {"action": "reattempt", "date": "2026-12-22", "slot": "evening", "note": "called"})
    assert book.status_code == 409
    assert env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED") == []


# ------------------------------------------------------------------ manual outcomes


async def test_manual_booking_writes_once_and_a_repeat_or_change_writes_nothing(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await post(env, f"/conversations/{conv}/takeover", agent)
    body = {"action": "reattempt", "date": "2026-12-22", "slot": "evening", "note": "customer confirmed on a call"}
    r = await post(env, f"/conversations/{conv}/action", agent, body)
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["messages"]
    again = await post(env, f"/conversations/{conv}/action", agent, body)  # a double click
    assert again.status_code == 200 and again.json()["replayed"] is True
    other = await post(env, f"/conversations/{conv}/action", agent, {"action": "rto", "note": "changed mind"})
    assert other.status_code == 409
    assert len(env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1 and len(env.fake.writes(awb)) == 1
    assert again.json()["messages"] == []  # the customer is told once, not once per click
    async with env.services.sessionmaker() as s:
        done = (await s.execute(select(Message.text).where(Message.sender == "agent"))).scalars().all()
    assert len(done) == 1 and done[0].startswith("Done!")
    c = await conv_of(env, conv)
    assert (c.state, c.final_outcome, c.controller) == ("RESOLVED", "reattempt", "human")
    tl = await timeline(env, awb)
    assert ("AGENT_ACTION", f"agent:{AGENT[0]}") in tl and ("TMS_WRITE_DONE", f"agent:{AGENT[0]}") in tl
    assert ("OUTCOME_CONFIRMED", "customer") not in tl  # the agent's booking is not a customer "yes"


async def test_manual_booking_after_the_bot_booked_is_refused(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    await env.say(conv, "yes")
    assert len(env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1
    await post(env, f"/conversations/{conv}/takeover", agent)
    r = await post(env, f"/conversations/{conv}/action", agent,
                   {"action": "reattempt", "date": "2026-12-23", "slot": "morning", "note": "asked again"})
    assert r.status_code == 409
    assert len(env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_manual_booking_is_validated_like_the_bot(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await post(env, f"/conversations/{conv}/takeover", agent)
    act = f"/conversations/{conv}/action"
    sunday_27 = {"action": "reattempt", "date": "2026-12-27", "slot": "evening", "note": "called"}
    too_far = await post(env, act, agent, sunday_27)
    assert too_far.status_code == 422 and "too far" in too_far.json()["detail"]
    past = await post(env, act, agent, {"action": "reattempt", "date": "2026-12-20", "slot": "evening", "note": "xyz"})
    assert past.status_code == 422 and "past" in past.json()["detail"]
    env.set_now(env.now[0] + timedelta(days=3))  # Thursday: Sunday is inside the window, and still refused
    sunday = await post(env, act, agent, sunday_27)
    assert sunday.status_code == 422 and "sunday" in sunday.json()["detail"]
    no_note = await post(env, act, agent, {"action": "rto"})
    assert no_note.status_code == 422
    pin = await post(env, act, agent, {"action": "address", "line1": "12 MG Road", "pincode": "999999", "note": "call"})
    assert pin.status_code == 422 and "not serviceable" in pin.json()["detail"]
    assert env.fake.writes(awb) == []
    ok = await post(env, act, agent, {"action": "address", "line1": "12 MG Road", "landmark": "near the temple",
                                      "pincode": "560001", "note": "confirmed by phone"})
    assert ok.status_code == 200 and ok.json()["status"] == "done"
    assert len(env.fake.timeline_events(awb, "ADDRESS_UPDATED")) == 1


async def test_takeover_during_a_parked_write_still_lands_it_once(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    env.faults.extend(["500"] * 6)
    await env.say(conv, "yes")
    assert (await conv_of(env, conv)).state == "WRITE_PENDING"
    await post(env, f"/conversations/{conv}/takeover", agent)
    env.set_now(env.now[0] + timedelta(minutes=2))
    assert await retry_due_writes(env.services) == 1
    c = await conv_of(env, conv)
    assert (c.state, c.final_outcome, c.controller) == ("RESOLVED", "reattempt", "human")
    assert len(env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_release_after_the_agent_talked_repeats_the_proposal_before_any_booking(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    proposal = (await env.say(conv, "tomorrow evening")).json()["messages"][0]["text"]
    assert (await conv_of(env, conv)).state == "CONFIRMING"
    await post(env, f"/conversations/{conv}/takeover", agent)
    env.set_now(env.now[0] + timedelta(minutes=1))
    await post(env, f"/conversations/{conv}/reply", agent, {"text": "Would Saturday morning suit you better?"})
    r = await post(env, f"/conversations/{conv}/release", agent)
    assert r.json()["messages"] == [proposal]  # asked again: the next "yes" answers this, not the agent's idea
    c = await conv_of(env, conv)
    assert (c.state, c.controller) == ("CONFIRMING", "bot")
    assert env.fake.writes(awb) == []  # nothing booked on release


async def test_release_without_new_messages_does_not_repeat_the_proposal(env):
    agent = await login(env, AGENT)
    _, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    await post(env, f"/conversations/{conv}/takeover", agent)
    assert (await post(env, f"/conversations/{conv}/release", agent)).json()["messages"] == []


async def test_a_refused_manual_action_keeps_what_the_customer_booked(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    await env.say(conv, "yes")
    await post(env, f"/conversations/{conv}/takeover", agent)
    refused = await post(env, f"/conversations/{conv}/action", agent, {"action": "rto", "note": "x y z"})
    assert refused.status_code == 409
    await post(env, f"/conversations/{conv}/release", agent)
    reply = (await env.say(conv, "when will it come?")).json()["messages"][0]["text"]
    assert "evening" in reply and "return" not in reply.lower()  # still the booked re-attempt, not an RTO


async def test_manual_action_while_a_landed_write_looks_parked_resolves_it_and_tells_the_customer(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    env.faults.extend(["commit_then_500"] + ["500"] * 30)  # it lands, but every answer and re-check fails
    await env.say(conv, "yes")
    env.faults.clear()
    assert (await conv_of(env, conv)).state == "WRITE_PENDING"
    assert len(env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")) == 1
    await post(env, f"/conversations/{conv}/takeover", agent)
    r = await post(env, f"/conversations/{conv}/action", agent, {"action": "rto", "note": "customer called"})
    assert r.status_code == 409  # the re-attempt is what the TMS has
    c = await conv_of(env, conv)
    assert (c.state, c.final_outcome) == ("RESOLVED", "reattempt")
    async with env.services.sessionmaker() as s:
        last = (await s.execute(select(Message.text).where(Message.sender == "agent"))).scalars().all()
    assert last and last[-1].startswith("Done!")  # the customer finally hears the result
    assert len(env.fake.writes(awb)) == 1


async def test_a_different_manual_outcome_while_the_tms_is_down_leaves_the_parked_write_alone(env):
    agent = await login(env, AGENT)
    awb, conv = await start(env)
    await env.say(conv, "tomorrow evening")
    env.faults.extend(["500"] * 40)  # the TMS is down: the customer's re-attempt is parked
    await env.say(conv, "yes")
    assert (await conv_of(env, conv)).state == "WRITE_PENDING"
    await post(env, f"/conversations/{conv}/takeover", agent)
    r = await post(env, f"/conversations/{conv}/action", agent, {"action": "rto", "note": "customer called"})
    assert r.status_code == 409 and "unresolved" in r.json()["detail"]
    env.faults.clear()  # the TMS recovers; the background retry lands the parked write
    await post(env, f"/conversations/{conv}/release", agent)
    reply = (await env.say(conv, "ok?")).json()["messages"][0]["text"]
    c = await conv_of(env, conv)
    assert (c.state, c.final_outcome) == ("RESOLVED", "reattempt")
    assert "evening" in reply and "return" not in reply.lower()  # the bot describes what the TMS has
    assert len(env.fake.writes(awb)) == 1 and env.fake.timeline_events(awb, "RTO_INITIATED") == []


# ------------------------------------------------------------------ metrics


async def test_metrics_count_ndrs_and_saved_excludes_rto(env):
    agent = await login(env, AGENT)
    _, booked = await start(env)
    await env.say(booked, "tomorrow evening")
    await env.say(booked, "yes")
    _, returned = await start(env, "CUSTOMER_REFUSED")
    await env.say(returned, "please return it")
    await env.say(returned, "yes")
    _, stopped = await start(env)
    await env.say(stopped, "STOP")
    awb4, _ = await start(env)
    await env.start(awb4)  # two conversations, one NDR
    m = (await env.http.get("/api/console/metrics", headers=agent)).json()
    assert (m["ndrs"], m["contacted"], m["saved"], m["rto"], m["resolved"], m["opted_out"]) == (4, 4, 1, 1, 2, 1)
    assert m["saved_pct"] == 25.0 and m["delivered"] is None and m["median_ttr_minutes"] == 0.0
    assert m["inr_per_saved"] == 0.0  # rules only: no LLM spend
    assert (await env.http.get("/api/console/metrics?channel=webchat", headers=agent)).json()["ndrs"] == 0


# ------------------------------------------------------------------ live updates


async def test_the_feed_publishes_changed_ids_only_after_a_commit(env):
    seq = feed.seq
    awb, conv = await start(env)
    new_seq, convs, ndrs, complete = feed.since(seq)
    assert new_seq > seq and conv in convs and complete
    seq = feed.seq
    async with env.services.sessionmaker() as s:
        c = await s.get(Conversation, (await conv_of(env, conv)).id)
        c.state = "COLLECTING"
        await s.flush()
        await s.rollback()  # rolled back: nothing to announce
    assert feed.seq == seq


async def test_an_idle_stream_sends_heartbeats_without_sql_then_the_change(env):
    from tests.test_jobs_and_ingest import SQLCounter

    async def connected() -> bool:
        return False

    sql = SQLCounter(env)
    stream = sse_stream(connected, heartbeat=0.01)
    assert (await anext(stream)).startswith("retry:")
    assert await anext(stream) == ": ping\n\n"
    assert sql.n == 0
    nxt = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)
    feed.publish({"c-1"}, {"n-1"})
    event = await asyncio.wait_for(nxt, 1)
    while event == ": ping\n\n":
        event = await asyncio.wait_for(anext(stream), 1)
    assert event.startswith("event: change") and '"c-1"' in event and "text" not in event
    await stream.aclose()


# ------------------------------------------------------------------ customer web chat


async def test_web_chat_link_shows_the_chat_and_reaches_the_engine(env):
    awb, conv = await start(env)
    token = chat_token(env.services.settings.session_secret, conv)
    page = await env.http.get(f"/chat/{token}")
    assert page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
    t = (await env.http.get(f"/api/chat/{token}")).json()
    assert t["awb"] == awb and [m["sender"] for m in t["messages"]] == ["bot"]
    r = await env.http.post(f"/api/chat/{token}/messages", json={"text": "tomorrow evening"})
    assert r.status_code == 200 and r.json()["messages"]
    assert len((await env.http.get(f"/api/chat/{token}")).json()["messages"]) == 3
    forged = token[:-3] + "abc"
    assert (await env.http.get(f"/api/chat/{forged}")).status_code == 404
    assert (await env.http.get(f"/chat/{forged}")).status_code == 404
    assert (await env.http.post(f"/api/chat/{forged}/messages", json={"text": "yes"})).status_code == 404


async def test_browsers_land_on_the_console(env):
    r = await env.http.get("/", headers={"accept": "text/html"})
    assert r.status_code == 307 and r.headers["location"] == "/console"
    assert (await env.http.get("/")).json()["console"] == "/console"
    page = await env.http.get("/console")
    assert page.status_code == 200 and "console.js" in page.text


# ------------------------------------------------------------------ demo seeding


async def test_seed_creates_and_contacts_fresh_ndrs_then_cools_down(env):
    env.services.settings.tms_api_key = API_KEY
    lead = await login(env, LEAD)
    before = len(env.fake.ndrs)
    r = await post(env, "/seed", lead, {"count": 3})
    assert r.status_code == 202 and r.json() == {"started": 3}
    await asyncio.gather(*env.services.background)
    status = (await env.http.get("/api/console/seed", headers=lead)).json()
    assert (status["created"], status["contacted"], status["errors"], status["running"]) == (3, 3, 0, False)
    assert len(env.fake.ndrs) == before + 3
    rows = (await env.http.get("/api/console/conversations", headers=lead)).json()["rows"]
    assert len(rows) == 3 and {r["channel"] for r in rows} == {"webchat"}
    assert (await post(env, "/seed", lead, {"count": 3})).status_code == 429  # cooldown


async def test_seed_failures_say_why_without_the_key(env):
    env.services.settings.tms_api_key = "not-a-valid-key"
    lead = await login(env, LEAD)
    assert (await post(env, "/seed", lead, {"count": 1})).status_code == 202
    await asyncio.gather(*env.services.background)
    status = (await env.http.get("/api/console/seed", headers=lead)).json()
    assert (status["created"], status["errors"]) == (0, 1)
    assert "401" in status["last_error"] and "not-a-valid-key" not in status["last_error"]


async def test_seed_needs_a_tms_key(env):
    lead = await login(env, LEAD)
    assert (await post(env, "/seed", lead, {"count": 1})).status_code == 400


# ------------------------------------------------------------------ no-promise filter on agent text


@pytest.mark.parametrize("text", [
    "I will refund you tomorrow", "We'll give you a 10% discount", "we can process a refund for you",
    "You will get your money back", "There is no extra charge for the re-attempt", "Delivery is free of cost",
    "Aapke paise wapas mil jayenge", "Hum refund kar denge", "आपके पैसे वापस मिल जाएंगे", "हम रिफंड कर देंगे",
    "உங்கள் பணம் திரும்ப கிடைக்கும்", "நாங்கள் தள்ளுபடி தருவோம்",
])
def test_agent_promises_are_blocked_in_every_language(text):
    assert violates_policy(text) and agent_text_violation(text)


@pytest.mark.parametrize("text", [
    "Your refund has been processed", "refund ho jayega", "Delivery is free for you", "We won't charge you",
    "No need to pay anything", "मुफ्त डिलीवरी मिलेगी", "No problem, your refund has been processed",
    "Koi baat nahi, refund ho jayega", "Chinta mat kijiye, refund ho jayega", "कोई बात नहीं, रिफंड हो जाएगा",
    "Delivery bilkul free hogi", "The re-attempt will be free",
])
def test_agent_text_is_held_to_a_stricter_rule(text):
    assert agent_text_violation(text)


@pytest.mark.parametrize("text", [
    "Sorry, we can't offer discounts or refunds.", "We can deliver it on Tuesday evening.",
    "Kya hum order wapas bhej dein?", "क्या हम ऑर्डर वापस भेज दें?", "ஆர்டரைத் திருப்பி அனுப்பலாம்",
    "Your re-attempt is booked for tomorrow, 4 to 7 PM.", "Feel free to share a landmark.", "Hum refund nahi de sakte.",
    "Kal delivery ke liye free hain?", "We can plan the delivery when you're free.",
    "No problem, we will re-attempt tomorrow evening.", "Sorry, no refunds are possible on COD orders.",
])
def test_ordinary_agent_replies_pass(text):
    assert not violates_policy(text) and not agent_text_violation(text)
