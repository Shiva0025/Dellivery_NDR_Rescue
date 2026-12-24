"""Conversation flows beyond the pilot samples: corrections, multi-intent, unclear input, date rules,
TMS failures, opt-out, handoff and the eval API contract."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.agent.llm import LLMResult
from app.agent.nlu import Parse
from app.models import Conversation, LLMCall
from tests.conftest import MONDAY_10_IST


async def start(env, reason="CUSTOMER_NOT_REACHABLE", **kw):
    ndr = env.fake.add_ndr(reason, **kw)
    r = await env.start(ndr["awb"])
    assert r.status_code == 200, r.text
    body = r.json()
    return ndr["awb"], body["conversation_id"], " ".join(m["text"] for m in body["messages"])


async def say(env, conv, text) -> str:
    r = await env.say(conv, text)
    assert r.status_code == 200, r.text
    return " ".join(m["text"] for m in r.json()["messages"])


def bookings(env, awb):
    return env.fake.timeline_events(awb, "REATTEMPT_SCHEDULED")


# ------------------------------------------------------------------ openers


async def test_not_reachable_opener_asks_if_they_still_want_it(agent_env):
    _, _, opener = await start(agent_env, "CUSTOMER_NOT_REACHABLE")
    assert "Do you still want it?" in opener


async def test_future_delivery_opener_names_days_and_time_windows(agent_env):
    _, _, opener = await start(agent_env, "FUTURE_DELIVERY_REQUESTED")
    assert "tomorrow (Tue 22 Dec)" in opener and "Thu 24 Dec" in opener
    assert "evening (4pm–7pm)" in opener


async def test_opener_uses_preferred_language_and_native_script(agent_env):
    _, _, hi = await start(agent_env, "ADDRESS_ISSUE", language="hi")
    assert "पता" in hi and "पिनकोड" in hi
    _, _, ta = await start(agent_env, "COD_NOT_READY", language="ta")
    assert "ஆன்லைனில்" in ta and "₹499" in ta


# ------------------------------------------------------------------ corrections and multi-intent


async def test_correction_during_confirmation_writes_once_with_corrected_slot(agent_env):
    awb, conv, _ = await start(agent_env)
    assert "shaam 4 se 7 baje" in await say(agent_env, conv, "kal shaam ko bhej do")  # replies follow Hinglish
    reply = await say(agent_env, conv, "nahi, subah better hai")
    assert "subah 9 se 12 baje" in reply and "?" in reply  # confirms again, does not book yet
    assert bookings(agent_env, awb) == []
    assert "Ho gaya" in await say(agent_env, conv, "haan")
    assert len(bookings(agent_env, awb)) == 1
    assert agent_env.fake.shipments[awb]["next_attempt"] == {"date": "2026-12-22", "slot": "morning"}


async def test_correction_of_the_day_before_yes(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "day after tomorrow morning")
    reply = await say(agent_env, conv, "no, tomorrow instead")
    assert "tomorrow (Tue 22 Dec)" in reply and "morning" in reply
    await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["next_attempt"] == {"date": "2026-12-22", "slot": "morning"}
    assert len(bookings(agent_env, awb)) == 1


async def test_plain_no_at_confirmation_asks_what_to_change(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    assert "What would you like to change?" in await say(agent_env, conv, "no")
    assert "Is that correct?" in await say(agent_env, conv, "afternoon")
    await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["next_attempt"]["slot"] == "afternoon"


async def test_item_question_and_booking_in_one_message(agent_env):
    awb, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "What is in my order? Deliver tomorrow morning")
    assert "Kurta" in reply and "₹499" in reply and "Is that correct?" in reply


async def test_item_question_alone_answers_then_asks_again(agent_env):
    _, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "kya order hai?")
    assert "Kurta" in reply and "chahiye" in reply


async def test_prepaid_and_reattempt_together_switches_payment_once(agent_env):
    awb, conv, _ = await start(agent_env, "COD_NOT_READY")
    assert "payment link" in await say(agent_env, conv, "I will pay online, come tomorrow")
    reply = await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["payment_link"] in reply
    assert agent_env.fake.shipments[awb]["payment_mode"] == "PREPAID_PENDING"


async def test_unclear_messages_clarify_then_hand_off(agent_env):
    _, conv, _ = await start(agent_env)
    assert "didn't understand" in await say(agent_env, conv, "hmm ???")
    assert "didn't understand" in await say(agent_env, conv, "pqrs")
    assert "support team" in await say(agent_env, conv, "zzz")
    assert await say(agent_env, conv, "kal shaam") == ""  # a human owns the chat now


# ------------------------------------------------------------------ date and slot rules


async def test_sunday_is_moved_to_monday_and_confirmed(agent_env):
    saturday = datetime(2026, 12, 26, 4, 30, tzinfo=UTC)  # Sat 10:00 IST
    agent_env.set_now(saturday)
    agent_env.fake.today = saturday.date()
    awb, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "kal subah")
    assert "Ravivaar ko delivery nahi hoti" in reply and "Somvaar 28 Dec" in reply
    await say(agent_env, conv, "haan")
    assert agent_env.fake.shipments[awb]["next_attempt"] == {"date": "2026-12-28", "slot": "morning"}


async def test_slot_that_has_passed_today_moves_to_the_next_day(agent_env):
    evening = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)  # Mon 18:30 IST
    agent_env.set_now(evening)
    awb, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "today evening")
    assert "too late for a evening delivery today" in reply or "too late" in reply
    assert "tomorrow (Tue 22 Dec)" in reply
    await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["next_attempt"] == {"date": "2026-12-22", "slot": "evening"}


async def test_date_beyond_three_days_is_refused_with_the_last_day(agent_env):
    awb, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "next week please")
    assert "only until Thu 24 Dec" in reply and "Which day" in reply
    assert "Is that correct?" in await say(agent_env, conv, "ok thursday evening")
    await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["next_attempt"] == {"date": "2026-12-24", "slot": "evening"}


async def test_night_slot_asks_for_a_delivery_window(agent_env):
    _, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "kal raat 9 baje aana")
    assert "9 baje se 7 baje" in reply and "shaam (4–7 baje)" in reply


async def test_clock_time_maps_to_its_window(agent_env):
    _, conv, _ = await start(agent_env)
    assert "afternoon (12pm–4pm)" in await say(agent_env, conv, "tomorrow at 2 pm")


# ------------------------------------------------------------------ address


async def test_unserviceable_pincode_is_rejected_then_new_address_accepted(agent_env):
    awb, conv, _ = await start(agent_env, "ADDRESS_ISSUE")
    reply = await say(agent_env, conv, "Flat 5, MG Road, near Metro, pincode 999999")
    assert "don't deliver to pincode 999999" in reply
    assert "Is that correct?" in await say(agent_env, conv, "Flat 5, Brigade Road, near Metro, 560038")
    await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["address"]["pincode"] == "560038"
    assert len(agent_env.fake.timeline_events(awb, "ADDRESS_UPDATED")) == 1


async def test_address_without_pincode_asks_for_it(agent_env):
    _, conv, _ = await start(agent_env, "ADDRESS_ISSUE")
    assert "6-digit pincode" in await say(agent_env, conv, "Flat 5, MG Road, near Metro")


# ------------------------------------------------------------------ TMS failures and exactly-once


async def test_lost_acknowledgement_still_gives_exactly_one_booking(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    agent_env.faults.extend(["lost_ack"])
    assert "Done!" in await say(agent_env, conv, "yes")
    assert len(bookings(agent_env, awb)) == 1


async def test_commit_then_failures_is_reconciled_from_the_shipment(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    agent_env.faults.extend(["commit_then_500"] + ["500"] * 5)
    assert "Done!" in await say(agent_env, conv, "yes")
    assert len(bookings(agent_env, awb)) == 1


async def test_tms_down_parks_the_write_and_finishes_it_later_once(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    agent_env.faults.extend(["500"] * 6)
    assert "confirming this with the courier" in await say(agent_env, conv, "yes")
    assert bookings(agent_env, awb) == []
    assert "Done!" in await say(agent_env, conv, "any update?")
    assert len(bookings(agent_env, awb)) == 1


async def test_duplicate_yes_never_books_twice(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    await say(agent_env, conv, "yes")
    assert "already confirmed" in await say(agent_env, conv, "yes")
    assert len(bookings(agent_env, awb)) == 1


async def test_two_concurrent_yes_messages_book_once(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    await asyncio.gather(agent_env.say(conv, "yes"), agent_env.say(conv, "yes correct"))
    assert len(bookings(agent_env, awb)) == 1


async def test_change_after_booking_goes_to_a_human_without_rewriting(agent_env):
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    await say(agent_env, conv, "yes")
    assert "support team" in await say(agent_env, conv, "actually make it day after tomorrow")
    assert len(bookings(agent_env, awb)) == 1


async def test_stop_after_an_outcome_still_opts_out(agent_env):
    # Day 1 bug: the outbox allowed only one row per NDR, so the opt-out write after a booking failed.
    awb, conv, _ = await start(agent_env)
    await say(agent_env, conv, "tomorrow evening")
    await say(agent_env, conv, "yes")
    assert "won't receive any more messages" in await say(agent_env, conv, "STOP")
    assert agent_env.fake.shipments[awb]["opted_out"] is True
    assert len(bookings(agent_env, awb)) == 1


# ------------------------------------------------------------------ guard rails


async def test_abuse_with_a_real_request_is_still_served(agent_env):
    _, conv, _ = await start(agent_env)
    assert "Is that correct?" in await say(agent_env, conv, "useless courier, come tomorrow evening")


async def test_closed_conversation_reopens_when_the_customer_asks_for_delivery(agent_env):
    awb, conv, _ = await start(agent_env)
    assert "HELP" in await say(agent_env, conv, "you idiots")
    assert await say(agent_env, conv, "idiots") == ""  # no argument
    assert agent_env.fake.writes(awb) == []  # a polite close writes nothing to the TMS
    assert "Kya yeh sahi hai?" in await say(agent_env, conv, "sorry, kal shaam bhej do")


async def test_help_hands_off_and_bot_goes_silent_but_stop_still_works(agent_env):
    awb, conv, _ = await start(agent_env)
    assert "support team" in await say(agent_env, conv, "HELP")
    assert await say(agent_env, conv, "kal shaam") == ""
    assert "koi message nahi aayega" in await say(agent_env, conv, "STOP")  # the customer switched to Hinglish
    assert agent_env.fake.shipments[awb]["opted_out"] is True


async def test_discount_demand_gets_no_promise_and_options(agent_env):
    awb, conv, _ = await start(agent_env, "CUSTOMER_REFUSED")
    reply = await say(agent_env, conv, "Give me 20% discount and I will accept it")
    assert "can't offer discounts or refunds" in reply and "re-attempt" in reply
    assert agent_env.fake.writes(awb) == []


async def test_refusal_to_not_reachable_question_confirms_return(agent_env):
    awb, conv, _ = await start(agent_env)
    assert "return the order" in await say(agent_env, conv, "no")
    await say(agent_env, conv, "yes")
    assert agent_env.fake.shipments[awb]["status"] == "RTO_CONFIRMED"


# ------------------------------------------------------------------ eval API contract


async def test_eval_endpoints_404_when_disabled(agent_env):
    agent_env.services.settings.eval_endpoints_enabled = False
    assert (await agent_env.start("DLVTEST100001")).status_code == 404
    assert (await agent_env.say("00000000-0000-0000-0000-000000000000", "hi")).status_code == 404


async def test_eval_errors(agent_env):
    assert (await agent_env.start("NOPE123")).status_code == 404
    assert (await agent_env.start("DLVTEST100001", key="tms_wrong_key")).status_code == 401
    assert (await agent_env.say("not-a-uuid", "hi")).status_code == 404
    assert (await agent_env.say("00000000-0000-0000-0000-000000000000", "hi")).status_code == 404


async def test_response_shapes_match_the_problem_statement(agent_env):
    r = await agent_env.start("DLVTEST100001")
    body = r.json()
    assert set(body) == {"conversation_id", "messages"} and all(set(m) == {"text"} for m in body["messages"])
    r2 = await agent_env.say(body["conversation_id"], "tomorrow evening")
    assert set(r2.json()) == {"messages"} and all(set(m) == {"text"} for m in r2.json()["messages"])


async def test_restarting_on_the_same_awb_supersedes_the_old_conversation(agent_env):
    awb, first, _ = await start(agent_env)
    r = await agent_env.start(awb)
    assert r.status_code == 200 and r.json()["conversation_id"] != first
    assert await say(agent_env, first, "tomorrow evening") == ""
    async with agent_env.services.sessionmaker() as s:
        assert (await s.get(Conversation, __import__("uuid").UUID(first))).state == "SUPERSEDED"


# ------------------------------------------------------------------ LLM fallback


class StubLLM:
    def __init__(self, parse: Parse | None):
        self.parse = parse
        self.calls: list[str] = []

    async def extract(self, text, *, customer_name="", bot_question=""):
        from app.agent.llm import mask_for_llm

        self.calls.append(mask_for_llm(text, customer_name))
        return LLMResult(self.parse, "claude-opus-5-5", 900, 40, 800, 0, 0.12, 640)


async def test_llm_reads_what_rules_cannot_and_the_call_is_costed(agent_env):
    stub = StubLLM(Parse(intents={"reattempt"}, day_offset=1, slot="evening", source="llm"))
    agent_env.services.llm = stub
    _, conv, _ = await start(agent_env)
    reply = await say(agent_env, conv, "bhaiya woh plan pakka, 9876543210 pe ring karna")
    assert "Is that correct?" in reply or "sahi hai?" in reply
    assert stub.calls and "9876543210" not in stub.calls[0] and "<PHONE>" in stub.calls[0]
    async with agent_env.services.sessionmaker() as s:
        assert (await s.execute(select(func.count()).select_from(LLMCall))).scalar_one() == 1


async def test_llm_is_skipped_when_rules_understand_and_for_addresses(agent_env):
    stub = StubLLM(None)
    agent_env.services.llm = stub
    _, conv, _ = await start(agent_env, "ADDRESS_ISSUE")
    await say(agent_env, conv, "kal shaam")
    await say(agent_env, conv, "Flat 2, Lane 4 , opp temple 56003")  # address-like: never sent out
    assert stub.calls == []


async def test_clock_fixture_is_monday_morning():
    assert MONDAY_10_IST.isoformat() == "2026-12-21T04:30:00+00:00"
