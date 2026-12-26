"""Day 5: found on the live site on 23 Dec. After an unserviceable pincode, "where do you deliver?" was read as
"deliver it again" (it says "deliver") and the bot started booking a re-attempt to the old address."""

import re

import pytest

import tests.fake_tms as fake_tms
from app.agent.nlu import parse_message
from tests.test_brand_rules import NO_RTO, RETURN_WORDS, set_rules
from tests.test_brand_rules import env as env  # noqa: F401  (fixture)

COVERAGE = "I can't share a list of the areas we deliver to"


@pytest.mark.parametrize("text", [
    "where do you deliver?", "which areas do you deliver to", "which pincodes do you cover?",
    "do you deliver in Pune?", "kahan deliver karte ho", "aap kahan tak delivery karte ho?",
    "आप कहाँ डिलीवर करते हैं?", "நீங்கள் எங்கெல்லாம் டெலிவரி செய்கிறீர்கள்?",
])
def test_coverage_questions_are_not_a_request_to_deliver_again(text):
    p = parse_message(text)
    assert "coverage_question" in p.intents and "reattempt" not in p.intents


@pytest.mark.parametrize("text,intents", [
    ("where is my delivery?", {"where_question"}),  # not coverage: since 25 Dec it gets its own answer
    ("deliver tomorrow, same location", {"reattempt"}),
    ("do you deliver to 560038?", {"address", "reattempt"}),  # a pincode: checked like any other
    ("address sahi hai", set()),  # "the address is right" is not an address change
    ("which order is this", {"item_question"}),
])
def test_messages_that_only_look_alike_read_as_before(text, intents):
    assert parse_message(text).intents == intents


async def say(env, cid, text) -> str:
    r = await env.say(cid, text)
    assert r.status_code == 200, r.text
    return " ".join(m["text"] for m in r.json()["messages"])


async def test_the_live_conversation_now_asks_for_another_address(env, monkeypatch):
    monkeypatch.setattr(fake_tms, "UNSERVICEABLE", fake_tms.UNSERVICEABLE | {"560100"})
    ndr = env.fake.add_ndr("ADDRESS_ISSUE")
    cid = (await env.start(ndr["awb"])).json()["conversation_id"]
    await say(env, cid, "hi")
    address = "26/C, Electronics City Phase 1, Hosur Road, Bengaluru – 560100, opposite Infosys Gate 10"
    reply = await say(env, cid, address)
    assert reply.startswith("Sorry, we don't deliver to pincode 560100 yet.")
    reply = await say(env, cid, "where do you deliver?")
    assert reply.startswith(COVERAGE) and reply.endswith("or should we return the order?")
    assert "Which day" not in reply
    assert await say(env, cid, "i mean address ?") == (
        "Please share the full address with house/flat number, street, landmark and 6-digit pincode.")
    assert "Is that correct?" in await say(env, cid, "Flat 12, 3rd Cross, MG Road, near Metro station, 560038")
    assert (await say(env, cid, "yes")).startswith("Done!")
    writes = env.fake.writes(ndr["awb"])
    assert len(writes) == 1 and writes[0]["event"] == "ADDRESS_UPDATED" and "560038" in str(writes[0]["detail"])


async def test_a_coverage_question_at_the_proposal_is_not_a_yes(env):
    ndr = env.fake.add_ndr("CUSTOMER_NOT_REACHABLE")
    cid = (await env.start(ndr["awb"])).json()["conversation_id"]
    assert "Is that correct?" in await say(env, cid, "tomorrow evening")
    reply = await say(env, cid, "ok, where do you deliver?")
    assert reply.startswith(COVERAGE) and "Is that correct?" in reply
    assert env.fake.writes(ndr["awb"]) == []


async def test_the_coverage_answer_never_offers_a_return_when_the_brand_has_none(env):
    from tests.test_brand_rules import say as chat
    from tests.test_brand_rules import webchat

    await set_rules(env, actions=NO_RTO)
    _, cid, _ = await webchat(env, "ADDRESS_ISSUE")
    reply = await chat(env, cid, "which areas do you deliver to?")
    assert reply.startswith(COVERAGE) and not RETURN_WORDS.search(reply)


def test_every_language_has_the_coverage_answer():
    from app.agent import templates as tpl

    for lang in ("en", "hinglish", "hi", "ta"):
        text = tpl.render("info.coverage", lang)
        assert re.search(r"6", text) and not RETURN_WORDS.search(text)


# ------------------------------------------------------------------ the city of a new address
# Also found live on 23 Dec: the address write always took the NDR's city, so a Delhi address given for a
# Mumbai NDR was confirmed and written as "..., Delhi, near the park, Mumbai - 110033".


@pytest.mark.parametrize("text,city,line1", [
    ("House 21, Pocket C, Shalimar Bagh, Delhi 110033, near the park", "Delhi", "House 21, Pocket C, Shalimar Bagh"),
    ("B-7, Lajpat Nagar 2, New Delhi 110024, Central Market ke paas", "Delhi", "B-7, Lajpat Nagar 2"),
    ("26/C, Electronics City Phase 1, Hosur Road, Bangalore – 560100", "Bengaluru",
     "26/C, Electronics City Phase 1, Hosur Road"),
    ("12, அண்ணா சாலை, சென்னை 600001, LIC கட்டிடம் அருகில்", "Chennai", "12, அண்ணா சாலை"),
    ("Flat 7, Sai Residency, Baner Road, 411021", None, "Flat 7, Sai Residency, Baner Road"),
])
def test_a_city_named_in_the_address_is_its_own_field(text, city, line1):
    p = parse_message(text)
    assert (p.city, p.line1) == (city, line1)


async def change_address(env, address, ndr_city="Mumbai", ndr_pincode="400053"):
    ndr = env.fake.add_ndr("ADDRESS_ISSUE")
    ndr["address"].update(city=ndr_city, pincode=ndr_pincode)
    env.fake.shipments[ndr["awb"]]["address"] = dict(ndr["address"])
    cid = (await env.start(ndr["awb"])).json()["conversation_id"]
    confirm = await say(env, cid, address)
    assert (await say(env, cid, "yes")).startswith("Done!")
    return confirm, env.fake.shipments[ndr["awb"]]["address"]["city"]


@pytest.mark.parametrize("address,city", [
    ("House 21, Pocket C, Shalimar Bagh, Delhi 110033, near the park", "Delhi"),  # named by the customer
    ("Flat 12, 3rd Cross, MG Road, near Metro station, 560038", "Bengaluru"),  # from the pincode
    ("Shop 4, Link Road, Andheri West, 400058", "Mumbai"),  # same postal district as the NDR: its own city
    ("Ward 3, Station Road, Hajipur, 844101", "Mumbai"),  # unknown district: the NDR's city, as before
])
async def test_the_new_address_is_confirmed_and_written_with_the_right_city(env, address, city):
    confirm, written_city = await change_address(env, address)
    assert f"{city} - " in confirm and written_city == city
    if city != "Mumbai":
        assert "Mumbai" not in confirm


async def test_a_same_district_ndr_city_is_kept_even_if_the_table_says_otherwise(env):
    # Thane pincodes start with 400 too: a Thane NDR moving within 400xxx keeps "Thane", not "Mumbai".
    confirm, written_city = await change_address(env, "Flat 9, Hiranandani Estate, Ghodbunder Road, 400607",
                                                 ndr_city="Thane", ndr_pincode="400601")
    assert "Thane - 400607" in confirm and written_city == "Thane"



# Found live on 24 Dec: taking the city out of the street line left "14 Brigade Road" as the only part, and
# a street needs two parts, so the commonest short form was no longer read as an address at all.
@pytest.mark.parametrize("text,city,line1", [
    ("14 Brigade Road, Bengaluru 560038", "Bengaluru", "14 Brigade Road"),
    ("14, Brigade Road, Bangalore 560038", "Bengaluru", "14, Brigade Road"),
    ("12 MG Road, near the park, Bengaluru 560100", "Bengaluru", "12 MG Road"),
    ("22 Anna Salai, சென்னை 600002", "Chennai", "22 Anna Salai"),
    ("Bengaluru, 560038", "Bengaluru", None),  # a city and a pincode is not a street
    ("Sorry, 411021 hai", None, None),  # a pincode correction is not a new street line
])
def test_a_street_and_a_named_city_is_a_whole_address(text, city, line1):
    p = parse_message(text)
    assert (p.city, p.line1) == (city, line1)


async def test_the_short_street_and_city_form_books_the_new_address(env):
    confirm, written_city = await change_address(env, "14 Brigade Road, Bengaluru 560038")
    assert "14 Brigade Road" in confirm and "Bengaluru - 560038" in confirm and written_city == "Bengaluru"

# ------------------------------------------------------------------ found by the local load test


async def test_conversations_started_at_once_with_a_new_tms_key_all_open(agent_env):
    # Every first request with an unseen key used to insert the same tenant row; all but one failed with a
    # 500 on the primary key. An evaluator opening several conversations in parallel with a fresh key hits it.
    import asyncio

    awbs = [agent_env.fake.add_ndr("CUSTOMER_NOT_REACHABLE")["awb"] for _ in range(8)]
    responses = await asyncio.gather(*(agent_env.start(awb) for awb in awbs))
    assert [r.status_code for r in responses] == [200] * 8


async def test_an_opt_out_known_only_to_the_tms_still_silences_a_new_conversation(agent_env):
    # The TMS read moved out of the database session (it can wait a minute for a rate-limit slot).
    ndr = agent_env.fake.add_ndr("CUSTOMER_NOT_REACHABLE")
    agent_env.fake.shipments[ndr["awb"]]["opted_out"] = True  # STOP was given on another channel
    body = (await agent_env.start(ndr["awb"])).json()
    assert body["messages"] == []


def test_the_rate_limiter_keeps_a_margin_for_arrival_jitter():
    # The TMS counts a request when it arrives; reusing a slot exactly 60 s later caused 429s under load.
    from app.tms.ratelimit import ARRIVAL_MARGIN_SECONDS, limiter_for_key

    assert ARRIVAL_MARGIN_SECONDS >= 1
    assert limiter_for_key("tms_margin_check").window == 60 + ARRIVAL_MARGIN_SECONDS


# Found on the live site on 25 Dec: the 23 Dec fix knew only some wordings. "Can you list out what are address
# available for delivery?" was read as "deliver it again", and the bot offered days for the old address.
@pytest.mark.parametrize("text", [
    "can you list out what are address available for delivery ?", "is delivery available in my area",
    "is my area serviceable?", "what are the areas available for delivery", "kaun kaun se area mein delivery hoti hai",
    "konse address pe delivery ho sakti hai?", "क्या मेरे इलाके में डिलीवरी उपलब्ध है?",
    "எந்த முகவரிகளுக்கு டெலிவரி கிடைக்கும்?",
])
def test_other_wordings_of_the_coverage_question(text):
    p = parse_message(text)
    assert "coverage_question" in p.intents and "reattempt" not in p.intents


@pytest.mark.parametrize("text", [
    "can you deliver it tomorrow?", "please deliver again", "can you deliver at the same address?",
    "same address pe deliver kar do", "when will you deliver?", "is the delivery tomorrow evening?",
])
def test_requests_to_deliver_again_stay_requests(text):
    p = parse_message(text)
    assert "reattempt" in p.intents and "coverage_question" not in p.intents


async def test_the_25_dec_live_conversation_keeps_asking_for_the_address(env):
    ndr = env.fake.add_ndr("ADDRESS_ISSUE")
    cid = (await env.start(ndr["awb"])).json()["conversation_id"]
    reply = await say(env, cid, "can you list out what are address available for delivery ?")
    assert reply.startswith(COVERAGE) and "Which day" not in reply
    assert "full address" in reply  # the open question again: the address, not a day
    assert env.fake.writes(ndr["awb"]) == []
    assert "Is that correct?" in await say(env, cid, "Flat 12, 3rd Cross, MG Road, near Metro station, 560038")
    assert (await say(env, cid, "yes")).startswith("Done!")
    writes = env.fake.writes(ndr["awb"])
    assert len(writes) == 1 and writes[0]["event"] == "ADDRESS_UPDATED"
