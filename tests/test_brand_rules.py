"""Day 5: brand rules (G2). Tone, the outcomes the bot may offer and book, and its reply languages.

Web-chat conversations follow the brand's rules; eval API conversations always use the defaults; the
defaults reproduce the bot exactly (checked byte for byte against the 300 + 60 replays when built).
"""

import re
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.agent import templates as tpl
from app.agent.brand import ALL_ACTIONS, ALL_LANGUAGES, DEFAULT_RULES, BrandRules, load_rules, normalise
from app.auth import ensure_users
from app.ingest import ingest_awb
from app.jobs import send_due_reminders
from app.models import NDR, BrandSettings, Conversation, Message, OutboxWrite, TimelineEvent
from app.security import chat_token
from tests.fake_tms import API_KEY
from tests.test_console_and_webchat import AGENT, LEAD, login, post

RETURN_WORDS = re.compile(r"return|wapas|वापस|திருப்பி", re.IGNORECASE)
ONLINE_WORDS = re.compile(r"online|link|ऑनलाइन|लिंक|ஆன்லைன|லிங்க்", re.IGNORECASE)  # Tamil stem: ஆன்லைனில் too
TAMIL = re.compile(r"[\u0b80-\u0bff]")
DEVANAGARI = re.compile(r"[\u0900-\u097f]")
NO_RTO = ("reattempt", "address", "prepaid")


@pytest.fixture
async def env(agent_env):
    await ensure_users(agent_env.services)
    return agent_env


async def set_rules(env, brand="Plum", tone="friendly", actions=ALL_ACTIONS, languages=ALL_LANGUAGES):
    async with env.services.sessionmaker() as s:
        await s.merge(BrandSettings(brand=brand, tone=tone, allowed_actions=list(actions), languages=list(languages)))
        await s.commit()


async def webchat(env, reason="CUSTOMER_NOT_REACHABLE", **kwargs):
    """An NDR found by the poller: a web-chat conversation, opener sent. Returns (ndr, conversation id, opener)."""
    ndr = env.fake.add_ndr(reason, **kwargs)
    await ingest_awb(env.services, API_KEY, ndr["awb"], source="poll")
    async with env.services.sessionmaker() as s:
        conv = (await s.execute(select(Conversation).where(Conversation.ndr_id == ndr["ndr_id"]))).scalars().one()
        opener = (await s.execute(select(Message.text).where(Message.conversation_id == conv.id,
                                                             Message.sender == "bot"))).scalars().all()
    assert conv.channel == "webchat" and len(opener) == 1
    return ndr, str(conv.id), opener[0]


async def say(env, cid, text) -> str:
    token = chat_token(env.services.settings.session_secret, cid)
    r = await env.http.post(f"/api/chat/{token}/messages", json={"text": text})
    assert r.status_code == 200, r.text
    return " ".join(m["text"] for m in r.json()["messages"])


async def conv_of(env, cid) -> Conversation:
    async with env.services.sessionmaker() as s:
        return await s.get(Conversation, uuid.UUID(cid))


async def written(env, ndr) -> list[OutboxWrite]:
    async with env.services.sessionmaker() as s:
        return (await s.execute(select(OutboxWrite).where(OutboxWrite.ndr_id == ndr["ndr_id"]))).scalars().all()


async def handed_off_for_brand_rule(env, ndr, cid, action) -> None:
    c = await conv_of(env, cid)
    assert (c.state, c.controller) == ("HANDED_OFF", "human")
    assert await written(env, ndr) == [] and env.fake.writes(ndr["awb"]) == []
    async with env.services.sessionmaker() as s:
        events = (await s.execute(select(TimelineEvent).where(TimelineEvent.ndr_id == ndr["ndr_id"]))).scalars().all()
    assert any(e.type == "HANDED_OFF" and e.payload.get("reason") == f"brand_rule_{action}" for e in events)


# ------------------------------------------------------------------ the rules themselves


async def test_no_row_means_the_defaults(env):
    async with env.services.sessionmaker() as s:
        assert await load_rules(s, "Plum") == DEFAULT_RULES
    assert DEFAULT_RULES.reply_language("ta") == "ta" and DEFAULT_RULES.reply_language(None) == "en"


@pytest.mark.parametrize("tone,actions,languages,message", [
    ("cheeky", ["reattempt"], ["en"], "tone"),
    ("friendly", ["address"], ["en"], "re-attempt"),
    ("friendly", ["reattempt", "refund"], ["en"], "unknown outcome"),
    ("friendly", ["reattempt"], [], "at least one language"),
    ("friendly", ["reattempt"], ["fr"], "unknown language"),
])
def test_rules_are_validated(tone, actions, languages, message):
    with pytest.raises(ValueError, match=message):
        normalise(tone, actions, languages)


def test_reply_language_falls_back_to_the_closest_allowed_one():
    rules = BrandRules(languages=("hi", "en"))
    assert [rules.reply_language(x) for x in ("hinglish", "hi", "ta", "en", None)] == ["hi", "hi", "en", "en", "en"]
    assert BrandRules(languages=("ta",)).reply_language("en") == "ta"


# ------------------------------------------------------------------ outcomes the bot may not book


@pytest.mark.parametrize("lang", ALL_LANGUAGES)
async def test_without_rto_the_bot_never_offers_a_return(env, lang):
    await set_rules(env, actions=NO_RTO)
    for reason in ("CUSTOMER_REFUSED", "CUSTOMER_NOT_REACHABLE", "COD_NOT_READY", "FUTURE_DELIVERY_REQUESTED"):
        _, cid, opener = await webchat(env, reason, language=lang)
        assert not RETURN_WORDS.search(opener), (reason, opener)
        follow_up = await say(env, cid, "hmm")  # unclear: the bot asks its question again
        assert not RETURN_WORDS.search(follow_up), (reason, follow_up)


async def test_without_rto_a_return_request_goes_to_ops_and_nothing_is_written(env):
    await set_rules(env, actions=NO_RTO)
    ndr, cid, _ = await webchat(env, "CUSTOMER_REFUSED")
    reply = await say(env, cid, "please return the order")
    assert "support team" in reply
    await handed_off_for_brand_rule(env, ndr, cid, "rto")
    lead = await login(env, LEAD)
    queue = (await env.http.get("/api/console/conversations?queue=needs_agent", headers=lead)).json()["rows"]
    assert [r["id"] for r in queue] == [cid]


async def test_without_rto_a_no_to_do_you_want_it_goes_to_ops(env):
    await set_rules(env, actions=NO_RTO)
    ndr, cid, _ = await webchat(env, "CUSTOMER_NOT_REACHABLE")
    await say(env, cid, "no")
    await handed_off_for_brand_rule(env, ndr, cid, "rto")


async def test_without_rto_yes_still_books_a_re_attempt(env):
    await set_rules(env, actions=NO_RTO)
    ndr, cid, opener = await webchat(env, "CUSTOMER_REFUSED")
    assert opener.endswith("Would you like us to try delivering it again?")
    await say(env, cid, "yes")
    await say(env, cid, "tomorrow evening")
    assert (await say(env, cid, "yes")).startswith("Done!")
    assert len(env.fake.writes(ndr["awb"])) == 1


@pytest.mark.parametrize("lang", ALL_LANGUAGES)
async def test_without_prepaid_the_cod_opener_keeps_the_reason_but_offers_no_online_payment(env, lang):
    await set_rules(env, actions=("reattempt", "address", "rto"))
    _, cid, opener = await webchat(env, "COD_NOT_READY", language=lang)
    assert "₹499" in opener and not ONLINE_WORDS.search(opener)
    assert not ONLINE_WORDS.search(await say(env, cid, "hmm"))


async def test_without_prepaid_and_rto_the_cod_opener_only_offers_another_day(env):
    await set_rules(env, actions=("reattempt", "address"))
    _, _, opener = await webchat(env, "COD_NOT_READY")
    assert opener.endswith("Would you like us to come again on another day?")


async def test_without_prepaid_a_payment_request_goes_to_ops(env):
    await set_rules(env, actions=("reattempt", "address", "rto"))
    ndr, cid, _ = await webchat(env, "COD_NOT_READY")
    await say(env, cid, "I will pay online")
    await handed_off_for_brand_rule(env, ndr, cid, "prepaid")


async def test_without_address_changes_a_new_address_goes_to_ops(env):
    await set_rules(env, actions=("reattempt", "prepaid", "rto"))
    ndr, cid, opener = await webchat(env, "ADDRESS_ISSUE")
    assert "address" in opener  # the bot still asks: ops need the address to decide
    await say(env, cid, "Flat 12, 3rd Cross, MG Road, near Metro station, 560038")
    await handed_off_for_brand_rule(env, ndr, cid, "address")


async def test_a_rule_changed_while_confirming_writes_nothing(env):
    ndr, cid, _ = await webchat(env, "CUSTOMER_NOT_REACHABLE")
    assert "return" in (await say(env, cid, "no")).lower()  # "...we will return the order. Is that correct?"
    assert (await conv_of(env, cid)).state == "CONFIRMING"
    await set_rules(env, actions=NO_RTO)  # ops switch returns off before the customer answers
    await say(env, cid, "yes")
    await handed_off_for_brand_rule(env, ndr, cid, "rto")


async def test_a_rule_changed_while_a_write_is_parked_still_lands_exactly_once(env):
    ndr, cid, _ = await webchat(env, "CUSTOMER_NOT_REACHABLE")
    await say(env, cid, "no")
    env.faults.extend(["500"] * 40)  # the TMS is down: the confirmed return is parked
    await say(env, cid, "yes")
    assert (await conv_of(env, cid)).state == "WRITE_PENDING"
    await set_rules(env, actions=NO_RTO)
    env.faults.clear()
    await say(env, cid, "ok?")  # the next message retries the parked write: the customer already said yes
    c = await conv_of(env, cid)
    assert (c.state, c.final_outcome) == ("RESOLVED", "rto")
    assert len(env.fake.writes(ndr["awb"])) == 1


async def test_after_a_brand_rule_handoff_the_released_chat_can_still_book_a_re_attempt(env):
    await set_rules(env, actions=NO_RTO)
    ndr, cid, _ = await webchat(env, "CUSTOMER_NOT_REACHABLE")
    await say(env, cid, "tomorrow evening")  # the bot proposes a re-attempt and waits for a yes
    await say(env, cid, "actually please return the order")
    await handed_off_for_brand_rule(env, ndr, cid, "rto")
    lead = await login(env, LEAD)
    await post(env, f"/conversations/{cid}/takeover", lead)
    env.set_now(env.now[0] + timedelta(minutes=1))
    await post(env, f"/conversations/{cid}/reply", lead, {"text": "We can't take returns in chat. Shall we deliver?"})
    released = await post(env, f"/conversations/{cid}/release", lead)
    assert released.json()["messages"] == []  # nothing left to confirm: no stale proposal is repeated
    c = await conv_of(env, cid)
    assert (c.state, c.state_data["pending"], c.state_data["draft"]) == ("COLLECTING", "want", {})
    assert "Is that correct?" in await say(env, cid, "ok, tomorrow evening then")
    assert (await say(env, cid, "yes")).startswith("Done!")
    assert len(env.fake.writes(ndr["awb"])) == 1


async def test_a_reminder_after_rto_was_switched_off_mid_proposal_asks_again_instead(env):
    ndr, cid, _ = await webchat(env, "CUSTOMER_NOT_REACHABLE")
    await say(env, cid, "no")  # proposal: "we will return the order. Is that correct?"
    await set_rules(env, actions=NO_RTO)
    env.set_now(env.now[0] + timedelta(hours=3))
    assert await send_due_reminders(env.services) == 1
    async with env.services.sessionmaker() as s:
        last = (await s.execute(select(Message.text).where(Message.conversation_id == uuid.UUID(cid))
                                .order_by(Message.created_at.desc()))).scalars().first()
    assert last.startswith("Just a reminder") and "Do you still want this order?" in last
    assert not RETURN_WORDS.search(last)
    c = await conv_of(env, cid)
    assert (c.state, c.state_data["pending"]) == ("COLLECTING", "want") and env.fake.writes(ndr["awb"]) == []


async def test_an_agent_can_still_book_what_the_bot_may_not(env):
    await set_rules(env, actions=NO_RTO)
    ndr, cid, _ = await webchat(env, "CUSTOMER_REFUSED")
    lead = await login(env, LEAD)
    assert (await post(env, f"/conversations/{cid}/takeover", lead)).status_code == 200
    r = await post(env, f"/conversations/{cid}/action", lead, {"action": "rto", "note": "customer called to refuse"})
    assert r.status_code == 200 and r.json()["status"] == "done"
    assert len(env.fake.writes(ndr["awb"])) == 1


# ------------------------------------------------------------------ languages and tone


async def test_an_english_only_brand_replies_in_english_and_still_hears_a_tamil_stop(env):
    await set_rules(env, languages=("en",))
    _, cid, opener = await webchat(env, "CUSTOMER_NOT_REACHABLE", language="ta")
    assert opener.startswith("Hi Test,") and not TAMIL.search(opener)
    reply = await say(env, cid, "நாளை மாலை டெலிவரி செய்யுங்கள்")  # "deliver tomorrow evening"
    assert reply and not TAMIL.search(reply)
    assert (await conv_of(env, cid)).language == "ta"  # what the customer writes is still recorded
    await say(env, cid, "நிறுத்து")  # STOP
    assert (await conv_of(env, cid)).state == "OPTED_OUT"


async def test_hinglish_falls_back_to_hindi_when_the_brand_has_no_hinglish(env):
    await set_rules(env, languages=("hi", "en"))
    _, _, opener = await webchat(env, "CUSTOMER_NOT_REACHABLE", language="hinglish")
    assert DEVANAGARI.search(opener)


@pytest.mark.parametrize("lang", ALL_LANGUAGES)
async def test_the_formal_tone_changes_every_opener(env, lang):
    await set_rules(env, tone="formal")
    for reason in ("CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "FUTURE_DELIVERY_REQUESTED", "CUSTOMER_REFUSED",
                   "COD_NOT_READY"):
        ndr, _, opener = await webchat(env, reason, language=lang)
        async with env.services.sessionmaker() as s:
            name = (await s.get(NDR, ndr["ndr_id"])).customer_name
        assert opener.startswith(tpl.greeting("formal", lang, name) + ","), opener
        assert not opener.startswith(tpl.greeting("friendly", lang, name) + ","), opener


async def test_the_formal_tone_confirms_without_the_casual_done(env):
    await set_rules(env, tone="formal")
    _, cid, opener = await webchat(env, "CUSTOMER_NOT_REACHABLE")
    assert opener.startswith("Dear Test Customer,")
    await say(env, cid, "tomorrow evening")
    assert (await say(env, cid, "yes")).startswith("Thank you. Your delivery is booked for")


# ------------------------------------------------------------------ eval API conversations


async def test_eval_conversations_always_use_the_defaults(env):
    await set_rules(env, tone="formal", actions=NO_RTO, languages=("ta",))
    ndr = env.fake.add_ndr("CUSTOMER_REFUSED")
    body = (await env.start(ndr["awb"])).json()
    opener = body["messages"][0]["text"]
    assert opener.startswith("Hi Test,") and "return" in opener
    await env.say(body["conversation_id"], "return it")
    await env.say(body["conversation_id"], "yes")
    assert len(env.fake.writes(ndr["awb"])) == 1  # the evaluator's RTO is booked as before


# ------------------------------------------------------------------ console API


async def test_anyone_can_read_the_rules_only_the_ops_head_can_change_them(env):
    await webchat(env)
    agent, lead = await login(env, AGENT), await login(env, LEAD)
    listing = (await env.http.get("/api/console/brands", headers=agent)).json()
    assert {"brand": "Plum", **DEFAULT_RULES.as_dict(), "customised": False} in listing["brands"]
    assert listing["can_edit"] is False and "eval API" in listing["note"]
    body = {"brand": "Plum", "tone": "formal", "actions": ["reattempt", "address"], "languages": ["en", "hi"]}
    assert (await env.http.put("/api/console/brands", json=body, headers=agent)).status_code == 403
    r = await env.http.put("/api/console/brands", json=body, headers=lead)
    assert r.status_code == 200 and r.json() == {**body, "customised": True}
    async with env.services.sessionmaker() as s:
        assert await load_rules(s, "Plum") == BrandRules("formal", ("reattempt", "address"), ("en", "hi"))
    r = await env.http.post("/api/console/brands/reset", json={"brand": "Plum"}, headers=lead)
    assert r.json()["customised"] is False
    async with env.services.sessionmaker() as s:
        assert await s.get(BrandSettings, "Plum") is None


@pytest.mark.parametrize("change,status", [
    ({"actions": ["address"]}, 422),
    ({"tone": "shouty"}, 422),
    ({"languages": []}, 422),
    ({"brand": "No Such Brand"}, 404),
])
async def test_bad_rules_are_refused(env, change, status):
    await webchat(env)
    lead = await login(env, LEAD)
    body = {"brand": "Plum", "tone": "friendly", "actions": ["reattempt"], "languages": ["en"], **change}
    assert (await env.http.put("/api/console/brands", json=body, headers=lead)).status_code == status


async def test_the_conversation_view_shows_the_rules_the_bot_follows(env):
    await set_rules(env, actions=NO_RTO, languages=("en",))
    _, cid, _ = await webchat(env)
    agent = await login(env, AGENT)
    d = (await env.http.get(f"/api/console/conversations/{cid}?tms=0", headers=agent)).json()
    assert d["brand_rules"] == {"tone": "friendly", "actions": list(NO_RTO), "languages": ["en"],
                                "eval_defaults": False}
    ndr = env.fake.add_ndr("CUSTOMER_REFUSED")
    eval_id = (await env.start(ndr["awb"])).json()["conversation_id"]
    d = (await env.http.get(f"/api/console/conversations/{eval_id}?tms=0", headers=agent)).json()
    assert d["brand_rules"]["eval_defaults"] is True and d["brand_rules"]["actions"] == list(ALL_ACTIONS)
