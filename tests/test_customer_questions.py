"""Day 5: what customers ask. Found on the live site on 25 Dec: "Hi, can you give my address" got "didn't
understand", "yes, but I want to confirm address" was taken as a yes and asked for a day, and "adress please"
was ignored. A probe of 66 everyday messages at four points of the conversation then found more: a yes-word
inside a question ("is my phone number correct?") booked at the confirmation, and "डिलीवरी वाला आया ही नहीं"
("the delivery man never came") was offered a return."""

import json
import re
from pathlib import Path

import pytest

from app.agent.nlu import parse_message
from app.security import chat_token
from tests.test_brand_rules import NO_RTO, set_rules, webchat
from tests.test_brand_rules import env as env  # noqa: F401  (fixture)
from tests.test_brand_rules import say as chat_say

ON_FILE = "The address we have for this order is: 1, Test Street, Delhi - 110033."
CHECK = "If the address we have is right, tell us a day and time for the delivery."
SORRY = "Sorry about the missed delivery."


async def say(env, cid, text) -> str:
    r = await env.say(cid, text)
    assert r.status_code == 200, r.text
    return " ".join(m["text"] for m in r.json()["messages"])


async def start(env, reason="CUSTOMER_NOT_REACHABLE", **kwargs):
    ndr = env.fake.add_ndr(reason, **kwargs)
    return ndr, (await env.start(ndr["awb"])).json()["conversation_id"]


def events(env, ndr) -> list[str]:
    return [w["event"] for w in env.fake.writes(ndr["awb"])]


# --------------------------------------------------------------------------- the address on file

@pytest.mark.parametrize("text", [
    "Hi, can you give my address", "yes , but i want to confirm address", "adress please", "address?",
    "what address do you have?", "which address will you deliver to?", "what is the delivery address?",
    "is my address correct?", "do you have my address?", "please share my address", "tell me my address",
    "mera address kya hai", "address batao", "पता बताइए", "मेरा पता क्या है?", "என் முகவரி என்ன?",
])
def test_questions_about_the_address_on_file(text):
    p = parse_message(text)
    assert "address_question" in p.intents and "reattempt" not in p.intents


@pytest.mark.parametrize("text,intent", [
    ("I want to give my address", "address"), ("I'll send the address", "address"),
    ("can you deliver to my office address?", "address"),
    ("can you list out what are address available for delivery ?", "coverage_question"),
    ("I want to change my address", "address"),
])
def test_offers_of_a_new_address_are_not_questions_about_the_old_one(text, intent):
    p = parse_message(text)
    assert intent in p.intents and "address_question" not in p.intents


@pytest.mark.parametrize("text", ["mujhe pata nahi", "मुझे पता नहीं, डिलीवरी कब होगी?"])
def test_pata_nahi_means_i_dont_know(text):
    p = parse_message(text)
    assert not p.intents & {"address_question", "coverage_question"} and p.hesitant and not p.yes


async def test_the_25_dec_live_chat_shows_the_address_and_then_books_once(env):
    ndr, cid = await start(env)
    reply = await say(env, cid, "Hi, can you give my address")
    assert reply.startswith(ON_FILE) and CHECK in reply
    reply = await say(env, cid, "yes , but i want to confirm address")
    assert ON_FILE in reply and "Which day" not in reply  # the "yes" was not taken as a booking
    assert ON_FILE in await say(env, cid, "adress please")
    assert "Which day" in await say(env, cid, "yes")
    assert "What time on" in await say(env, cid, "tomorrow")
    assert "Is that correct?" in await say(env, cid, "evening")
    assert events(env, ndr) == []
    assert (await say(env, cid, "yes")).startswith("Done!")
    assert events(env, ndr) == ["REATTEMPT_SCHEDULED"]


async def test_an_address_issue_chat_asks_whether_the_address_on_file_is_right(env):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    reply = await say(env, cid, "what is my address?")
    assert reply.startswith(ON_FILE) and CHECK in reply
    assert "Which day" in await say(env, cid, "the address is correct")
    ndr2, cid2 = await start(env, "ADDRESS_ISSUE")
    await say(env, cid2, "what is my address?")
    assert "full address" in await say(env, cid2, "no")  # wrong: now the new address
    assert "Is that correct?" in await say(env, cid2, "Flat 12, 3rd Cross, MG Road, 560038")
    assert (await say(env, cid2, "yes")).startswith("Done!")
    assert events(env, ndr2) == ["ADDRESS_UPDATED"] and events(env, ndr) == []


async def test_a_street_alone_answers_is_the_address_right(env):
    ndr, cid = await start(env)
    await say(env, cid, "what is my address?")
    reply = await say(env, cid, "No, it is 14 Brigade Road Bengaluru 560038")
    assert "14 Brigade Road" in reply and "Is that correct?" in reply


async def test_the_address_question_after_a_new_address_never_shows_the_old_one(env):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    await say(env, cid, "Flat 12, 3rd Cross, MG Road, 560038")
    reply = await say(env, cid, "what is my address?")
    assert "Test Street" not in reply and "Flat 12, 3rd Cross, MG Road" in reply
    assert events(env, ndr) == []


@pytest.mark.parametrize("text,ask_day", [
    ("same address", "Which day"), ("the address is correct", "Which day"), ("address sahi hai", "kaunsa din"),
])
async def test_same_address_in_an_address_issue_chat_books_a_new_attempt_there(env, text, ask_day):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    assert ask_day in await say(env, cid, text)
    assert events(env, ndr) == []


# --------------------------------------------------------------------------- consent at the confirmation

TO_CONFIRM = {
    "CUSTOMER_NOT_REACHABLE": ("tomorrow evening", "REATTEMPT_SCHEDULED"),
    "COD_NOT_READY": ("I will pay online", "PAYMENT_LINK_SENT"),
    "CUSTOMER_REFUSED": ("I don't want it, return it", "RTO_CONFIRMED"),
    "ADDRESS_ISSUE": ("Flat 12, 3rd Cross, MG Road, 560038", "ADDRESS_UPDATED"),
}
NOT_A_YES = ["is my phone number correct?", "my address is right, the courier didn't find it", "correct?",
             "is that ok?", "nobody called me", "who is this?", "what are the time slots?", "thank you",
             "சரியா?", "डिलीवरी वाला आया ही नहीं",
             # Hinglish, Hindi, Tamil (25 Dec probe): "address confirm karna hai" used to book
             "address confirm karna hai", "sahi hai kya?", "theek hai?", "सही है क्या?", "मेरा फ़ोन नंबर सही है क्या?",
             "என் போன் நம்பர் சரியா?", "dhanyavaad"]


@pytest.mark.parametrize("reason", sorted(TO_CONFIRM))
async def test_a_yes_word_in_a_question_or_about_something_else_books_nothing(env, reason):
    setup, event = TO_CONFIRM[reason]
    ndr, cid = await start(env, reason)
    assert "?" in await say(env, cid, setup)
    for text in NOT_A_YES + (["the address is correct", "same address"] if reason != "ADDRESS_ISSUE" else []):
        reply = await say(env, cid, text)
        assert events(env, ndr) == [], (reason, text, reply)
        assert "?" in reply, (reason, text, reply)  # the question is asked again
    await say(env, cid, "yes")
    assert events(env, ndr) == [event]


async def test_the_address_is_correct_confirms_a_new_address(env):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    await say(env, cid, "Flat 12, 3rd Cross, MG Road, 560038")
    assert (await say(env, cid, "the address is correct")).startswith("Done!")
    assert events(env, ndr) == ["ADDRESS_UPDATED"]


@pytest.mark.parametrize("text", ["why not", "Yes, correct", "yes, can the courier call first?", "ok", "haan"])
def test_real_yeses_stay_yes(text):
    assert parse_message(text).yes


# --------------------------------------------------------------------------- complaints and questions

@pytest.mark.parametrize("text,lang_sorry", [
    ("the delivery boy never came, I was at home the whole day", SORRY),
    ("I was home, why did you mark it failed?", SORRY),
    ("delivery boy aaya hi nahi, main ghar pe hi tha", "maafi chahte hain"),
    ("डिलीवरी वाला आया ही नहीं", "माफ़ी चाहते हैं"),
])
async def test_a_complaint_gets_an_apology_and_a_new_day_not_a_return(env, text, lang_sorry):
    ndr, cid = await start(env)
    reply = await say(env, cid, text)
    assert lang_sorry in reply and "return" not in reply and "वापस" not in reply and "wapas" not in reply
    assert events(env, ndr) == []


@pytest.mark.parametrize("text,expect", [
    ("who is this?", "This is Plum delivery support"), ("is this a scam?", "This is Plum delivery support"),
    ("kaun bol raha hai", "Yeh Plum delivery support hai"), ("कौन बोल रहा है?", "यह Plum डिलीवरी सपोर्ट है"),
    ("யார் பேசுறது?", "இது Plum டெலிவரி உதவி மையம்"),
    ("what are the time slots?", "morning (9am–12pm), afternoon (12pm–4pm) or evening (4pm–7pm)"),
    ("can you come after 8 pm?", "evening (4pm–7pm)"),
    ("is my phone number correct?", "I can't check or change the phone number"),
    ("my brother will receive it", "Please make sure someone is at the address to receive it and pay ₹499"),
    ("I don't have cash right now", "Would you like to pay online, have us come again another day"),
])
async def test_everyday_questions_get_an_answer(env, text, expect):
    ndr, cid = await start(env)
    reply = await say(env, cid, text)
    assert expect in reply and "didn't understand" not in reply
    assert events(env, ndr) == []


async def test_a_landmark_alone_updates_the_address_on_file_after_a_yes(env):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    reply = await say(env, cid, "landmark is Apollo pharmacy")
    assert "1, Test Street, near Apollo pharmacy, Delhi - 110033" in reply and "Is that correct?" in reply
    assert events(env, ndr) == []
    assert (await say(env, cid, "yes")).startswith("Done!")
    address = env.fake.shipments[ndr["awb"]]["address"]
    assert (address["line1"], address["landmark"], address["pincode"]) == ("1, Test Street", "Apollo pharmacy",
                                                                          "110033")


async def test_the_first_unclear_reply_says_what_the_bot_can_do_within_the_brand_rules(env):
    await set_rules(env, actions=NO_RTO)
    _, cid, _ = await webchat(env)
    reply = await chat_say(env, cid, "asdfgh")
    assert "didn't understand" in reply and "I can help with" in reply
    assert "returning the order" not in reply and "talking to a person" in reply
    reply = await chat_say(env, cid, "qwerty")
    assert "didn't understand" in reply and "I can help with" not in reply  # once is enough


@pytest.mark.parametrize("text", ["hmm", "?", "hmmm", "हम्म", "ம்ம்", "..."])
async def test_hmm_or_a_question_mark_repeats_the_question_without_didnt_understand(env, text):
    ndr, cid = await start(env)
    reply = await say(env, cid, text)
    assert "didn't understand" not in reply and "samajh nahi" not in reply and "?" in reply, reply
    assert events(env, ndr) == []


# --------------------------------------------------------------------------- the same in Hinglish, Hindi and Tamil

@pytest.mark.parametrize("text,expect", [
    ("ye scam hai kya?", "Yeh Plum delivery support hai"),
    ("kitna paisa dena hai?", "Aapka order: Kurta"), ("यह कौन सा ऑर्डर है?", "आपका ऑर्डर: Kurta"),
    ("இது எந்த ஆர்டர்?", "உங்கள் ஆர்டர்: Kurta"),
    ("mera address batao", "Is order ke liye hamare paas yeh address hai"),
    ("address confirm karna hai", "Is order ke liye hamare paas yeh address hai"),
    ("मेरा पता बताइए", "इस ऑर्डर के लिए हमारे पास यह पता है"), ("என் முகவரியை சொல்லுங்கள்", "எங்களிடம் உள்ள முகவரி"),
    ("delivery kyun nahi hui?", "maafi chahte hain"), ("किसी ने फ़ोन नहीं किया", "माफ़ी चाहते हैं"),
    ("யாரும் கால் பண்ணல", "மன்னிக்கவும்"),
    ("mere bhai le lega", "address par koi ise lene aur ₹499 dene"), ("मेरा भाई ले लेगा", "पते पर कोई इसे लेने और ₹499"),
    ("என் தம்பி வாங்கிக்குவான்", "யாராவது இருப்பதை"),
    ("time slots kya hai?", "Hamare delivery time slots hain"), ("डिलीवरी का समय क्या है?", "हमारे डिलीवरी के समय हैं"),
    ("டெலிவரி நேரம் என்ன?", "எங்கள் டெலிவரி நேரங்கள்"), ("இரவு 8 மணிக்கு மேல வர முடியுமா?", "எங்கள் டெலிவரி நேரங்கள்"),
    # an address-issue chat checks the address on file before any day
    ("kab aaoge?", "hamare paas yeh address"), ("कब आएगा?", "हमारे पास यह पता"), ("எப்போ வருவீங்க?", "எங்களிடம் உள்ள முகவரி"),
    ("abhi cash nahi hai", "online payment"), ("अभी पैसे नहीं हैं", "ऑनलाइन भुगतान"), ("இப்போ பணம் இல்ல", "ஆன்லைனில்"),
    ("wahi address", "kaunsa din"), ("वही पता", "कौन-सा दिन"), ("அதே முகவரி", "எந்த நாள்"),
])
async def test_everyday_questions_in_hinglish_hindi_and_tamil_get_an_answer_in_that_language(env, text, expect):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    reply = await say(env, cid, text)
    assert expect in reply, reply
    assert not any(w in reply for w in ("didn't understand", "samajh nahi", "समझ नहीं", "புரியவில்லை"))
    assert events(env, ndr) == []


@pytest.mark.parametrize("text,expect", [
    ("landmark Apollo pharmacy hai", "1, Test Street, Apollo pharmacy ke paas, Delhi - 110033"),
    ("SBI ATM ke paas", "1, Test Street, SBI ATM ke paas, Delhi - 110033"),
    ("अपोलो फार्मेसी के पास", "1, Test Street, अपोलो फार्मेसी के पास, Delhi - 110033"),
    ("அப்போலோ பார்மசி அருகில்", "1, Test Street, அப்போலோ பார்மசி அருகில், Delhi - 110033"),
])
async def test_a_landmark_alone_in_any_language(env, text, expect):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    assert expect in await say(env, cid, text)
    assert events(env, ndr) == []


# --------------------------------------------------------------------------- advisor review, 25 Dec

REAL_YES = ["yes", "yes please", "yes, that's correct", "correct", "sure", "ok go ahead", "yes confirm", "yep, book it",
            "haan", "haan ji", "haan sahi hai", "theek hai", "haan bhej do", "ji haan", "haan kar do", "bilkul",
            "हाँ", "हाँ जी", "हाँ, सही है", "ठीक है", "बिल्कुल", "जी हाँ", "हाँ भेज दो", "हाँ, क्यों नहीं",
            "ஆமாம்", "சரி", "ஆமாம், சரியாக உள்ளது", "சரியா இருக்கு", "ஓகே", "ஆமா சரி", "சரிங்க", "ஆமாங்க",
            "haan bhej do, pichli baar koi nahi aaya", "yes please, nobody came last time"]


@pytest.mark.parametrize("reason", sorted(TO_CONFIRM))
async def test_every_real_yes_books_exactly_once(env, reason):
    setup, event = TO_CONFIRM[reason]
    extra = {"COD_NOT_READY": ["haan, cash nahi hai"],
             "ADDRESS_ISSUE": ["haan, address confirm kar do", "yes, confirm the address"]}.get(reason, [])
    for text in REAL_YES + extra:
        ndr, cid = await start(env, reason)
        await say(env, cid, setup)
        reply = await say(env, cid, text)
        assert events(env, ndr) == [event], (reason, text, reply)


@pytest.mark.parametrize("reason,text,want_any,must_not", [
    ("ADDRESS_ISSUE", "address sahi nahi hai", ["address bhejiye"], "kaunsa din"),
    ("ADDRESS_ISSUE", "पता सही नहीं है", ["पता भेजिए"], "कौन-सा दिन"),
    ("ADDRESS_ISSUE", "not the same address", ["full address"], "Which day"),
    ("CUSTOMER_NOT_REACHABLE", "nobody came, cancel the order", ["return the order"], "Which day"),
    ("CUSTOMER_NOT_REACHABLE", "delivery boy nahi aaya, cancel kar do", ["wapas bhej"], "kaunsa din"),
    ("CUSTOMER_NOT_REACHABLE", "do not come", [""], SORRY),
    ("CUSTOMER_NOT_REACHABLE", "do not deliver", [""], SORRY),
    ("ADDRESS_ISSUE", "nobody called me", [ON_FILE], "Which day"),
    ("ADDRESS_ISSUE", "why was it not delivered?", [ON_FILE], "Which day"),
    ("ADDRESS_ISSUE", "my brother will receive it", [ON_FILE], "Which day"),
    ("CUSTOMER_NOT_REACHABLE", "can I get the delivery boy's number?", ["support team"], "Which day"),
    ("CUSTOMER_NOT_REACHABLE", "can I pick it up from the hub?", ["support team"], "didn't understand"),
    ("CUSTOMER_NOT_REACHABLE", "what is the delivery charge?", ["₹499"], "Which day"),
    ("ADDRESS_ISSUE", "house number galat hai", ["address"], "phone number"),
    ("CUSTOMER_NOT_REACHABLE", "leave it at the door", [""], "anyone at the address"),
    ("CUSTOMER_NOT_REACHABLE", "I don't have cash right now", ["pay online"], "Which day"),
])
async def test_meanings_are_not_flipped(env, reason, text, want_any, must_not):
    ndr, cid = await start(env, reason)
    reply = await say(env, cid, text)
    assert any(w in reply for w in want_any) and must_not not in reply, reply
    assert events(env, ndr) == []


@pytest.mark.parametrize("text", ["kab aayega?", "my brother will receive it", "when can you deliver?",
                                  "what time will the courier come?", "delivery kyun nahi hui?", "who is this?"])
async def test_questions_after_a_booking_are_answered_not_sent_to_ops_as_a_change(env, text):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    await say(env, cid, "Flat 12, 3rd Cross, MG Road, 560038")
    await say(env, cid, "yes")
    reply = await say(env, cid, text)
    assert "support team" not in reply and "didn't understand" not in reply, reply
    assert events(env, ndr) == ["ADDRESS_UPDATED"]


# --------------------------------------------------------------------------- 40 messages written after the fixes

EVERYDAY = json.loads(Path("eval/everyday_questions_25dec.json").read_text())
# The reply each case must give (template key), checked strictly: the key is said, and every reply of the turn is
# in the customer's language. The loose text checks used before let three misses through (re-scored 25 Dec: 27/40).
EXPECT = {"who": "info.who", "confirm": "confirm.", "address_shown": "info.address_on_file", "nowrite": "confirm.",
          "sorry": "info.sorry_missed", "item": "info.item", "slots": "info.slots", "rto": "confirm.rto",
          "written": "done.reattempt"}


@pytest.mark.parametrize("lang,reason,turns,kind", EVERYDAY, ids=[f"{c[0]}-{c[3]}-{i}" for i, c in enumerate(EVERYDAY)])
async def test_everyday_messages_written_after_the_fixes(env, monkeypatch, lang, reason, turns, kind):
    """Run once before the fixes that followed them: 30/40 by the loose check of the time, 27/40 strict.
    Every chat opens in English (Delhi, no preferred language), so the other languages also test the switch."""
    from app.agent import engine as eng
    said: list[tuple[str, str]] = []
    orig = eng.Turn.say

    def record(self, key, **params):
        said.append((key, self.lang))
        return orig(self, key, **params)

    monkeypatch.setattr(eng.Turn, "say", record)
    ndr, cid = await start(env, reason)
    for text in turns:
        said.clear()
        reply = await say(env, cid, text)
        assert {lg for _, lg in said} == {lang}, f"{text!r} answered in {said}: {reply}"
    assert any(k.startswith(EXPECT[kind]) for k, _ in said), f"wanted {EXPECT[kind]}, said {said}: {reply}"
    assert not re.search("didn't understand|samajh nahi|समझ नहीं|புரியவில்லை", reply), reply
    assert len(events(env, ndr)) == (1 if kind == "written" else 0)


# --------------------------------------------------------------------------- live site, 25 Dec: the chat language holds

SCRIPT = {"hi": re.compile("[\u0900-\u097F]"), "ta": re.compile("[\u0B80-\u0BFF]"),
          "hinglish": re.compile(r"\b(hai|kar|aapki|ka|ke|kya|kijiye|bhejiye|bataiye)\b")}
FIRST = {"hi": "पता सही नहीं है", "ta": "வணக்கம்", "hinglish": "address sahi nahi hai"}


@pytest.mark.parametrize("lang", sorted(FIRST))
@pytest.mark.parametrize("follow", [
    ["Flat 12, 3rd Cross, MG Road, 560038", "ok"],
    ["Flat 12, 3rd Cross, MG Road", "560038", "ok"],
    ["near Apollo pharmacy", "ok"],
    ["Flat 12, 3rd Cross, MG Road, near Apollo pharmacy, 560038", "yes"],
])
async def test_an_address_in_latin_letters_keeps_a_hindi_tamil_or_hinglish_chat_in_its_language(env, lang, follow):
    """Live, 25 Dec: a Hindi chat got "To confirm the new address: ... Is that correct?" after an address in Latin
    letters. An address, pincode, landmark or "ok" is not English; every reply stays in the customer's language."""
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    for text in [FIRST[lang]] + follow:
        reply = await say(env, cid, text)
        assert SCRIPT[lang].search(reply) and "Is that correct" not in reply, (text, reply)
    assert events(env, ndr) == ["ADDRESS_UPDATED"]


async def test_real_english_words_still_switch_the_chat_to_english(env):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    await say(env, cid, "पता सही नहीं है")
    assert "Is that correct?" in await say(env, cid, "please deliver to Flat 12, MG Road, 560038")


@pytest.mark.parametrize("setup,text", [
    ("tomorrow evening", "yes, call me before coming"),
    ("kal shaam", "haan, aane se pehle call kar dena"),
    ("कल शाम", "हाँ, आने से पहले फ़ोन कर देना"),
    ("நாளை மாலை", "ஆமாம், வரதுக்கு முன்னாடி கால் பண்ணுங்க"),
])
async def test_yes_with_please_call_before_coming_books_once(env, setup, text):
    ndr, cid = await start(env, "CUSTOMER_NOT_REACHABLE")
    await say(env, cid, setup)
    await say(env, cid, text)
    assert events(env, ndr) == ["REATTEMPT_SCHEDULED"]


@pytest.mark.parametrize("text,lang,kept", [
    ("landmark shiv mandir ke saamne", None, "shiv mandir ke saamne"),
    ("लैंडमार्क शिव मंदिर के सामने", "hi", "शिव मंदिर के सामने"),
    ("லேண்ட்மார்க் சிவன் கோவில் எதிரில்", "ta", "சிவன் கோவில் எதிரில்"),
])
async def test_opposite_in_a_landmark_is_not_turned_into_near(env, text, lang, kept):
    """25 Dec: "शिव मंदिर के सामने" (opposite the temple) was confirmed as "near the temple"."""
    ndr, cid = await start(env, "ADDRESS_ISSUE", language=lang)
    reply = await say(env, cid, text)
    assert kept in reply and "के पास" not in reply and "அருகில்" not in reply and "ke paas" not in reply, reply
    await say(env, cid, "ok")
    assert kept in env.fake.shipments[ndr["awb"]]["address"]["landmark"]


@pytest.mark.parametrize("text", ["हेलो", "ஹலோ", "hello"])
async def test_hello_in_any_script_is_a_greeting(env, text):
    ndr, cid = await start(env)
    reply = await say(env, cid, text)
    assert "didn't understand" not in reply and "समझ नहीं" not in reply and "புரியவில்லை" not in reply, reply


async def test_yes_sent_twice_at_once_on_the_web_chat_books_once(env):
    """A double tap on the chat page: two "yes" requests at the same moment still make one TMS write."""
    import asyncio

    ndr, cid, _ = await webchat(env)
    token = chat_token(env.services.settings.session_secret, cid)
    url = f"/api/chat/{token}/messages"
    assert (await env.http.post(url, json={"text": "tomorrow evening"})).status_code == 200
    first, second = await asyncio.gather(env.http.post(url, json={"text": "yes"}),
                                         env.http.post(url, json={"text": "yes"}))
    assert first.status_code == 200 and second.status_code == 200
    assert events(env, ndr) == ["REATTEMPT_SCHEDULED"]
    # a refresh of the page mid-chat: the transcript comes back and the chat carries on
    page = (await env.http.get(f"/api/chat/{token}")).json()
    assert page["state"] == "RESOLVED" and any("Done!" in m["text"] for m in page["messages"])
    later = await env.http.post(url, json={"text": "when will it come?"})
    again = " ".join(m["text"] for m in later.json()["messages"])
    assert "Tue 22 Dec" in again and "didn't understand" not in again, again
    assert events(env, ndr) == ["REATTEMPT_SCHEDULED"]


@pytest.mark.parametrize("text,day", [
    ("koi aaya hi nahi kal", None), ("kal koi nahi aaya", None), ("कल कोई नहीं आया", None),
    ("kal shaam ko koi nahi aaya", None), ("kal raat koi nahi aaya", None), ("कल शाम को कोई नहीं आया", None),
    ("मैं कल घर पर नहीं था", None), ("delivery boy kal aaya tha par main nahi tha", None),
    ("kal shaam ko aana", 1), ("kal aaya tha, kal phir aana", 1),
    ("main kal ghar pe nahi tha, kal shaam ko bhej dena", 1),
    ("kal tak cash ho jayega", 1), ("कल शाम को आइए", 1), ("kal", 1), ("kal nahi, parso", 2),
    ("Main ghar pe nahi tha, kal dopahar theek hai", 1), ("main ghar pe nahi tha kal shaam chalega", 1),
    ("कल कोई नहीं आया, कल शाम ठीक है", 1),
])
def test_kal_with_a_past_verb_is_yesterday_not_a_delivery_day(text, day):
    """25 Dec, strict re-score: "koi aaya hi nahi kal" (nobody came yesterday) was read as "tomorrow"."""
    p = parse_message(text)
    assert p.day_offset == day
    if day is None:
        assert p.slot is None  # yesterday's "shaam" is not the time for the new delivery


def test_yesterday_clause_does_not_lend_its_time_to_the_new_day():
    p = parse_message("kal shaam ko koi nahi aaya, parso subah aa jao")
    assert (p.day_offset, p.slot) == (2, "morning")


async def test_nobody_came_yesterday_gets_an_apology_and_the_day_question(env):
    ndr, cid = await start(env, language="hinglish")
    reply = await say(env, cid, "koi aaya hi nahi kal")
    assert "maafi" in reply and "kaunsa din" in reply and "Mangalvaar 22 Dec) kis time" not in reply, reply
    assert events(env, ndr) == []


@pytest.mark.parametrize("text,day_word", [
    ("hold my order till thursday", "Thu 24 Dec"), ("please hold the delivery, I'm away till wednesday", "Wed 23 Dec"),
    ("delivery rok do guruvar tak", "Guruvaar 24 Dec"), ("डिलीवरी रोक दो गुरुवार तक", "24"),
    ("hold the delivery", "Which day"),
])
@pytest.mark.parametrize("before", [[], ["tomorrow evening"]])
async def test_hold_or_stop_until_a_day_means_wait_not_return(env, text, day_word, before):
    """Advisor review, 25 Dec: "hold my order till thursday" was offered a return."""
    ndr, cid = await start(env)
    for b in before:
        await say(env, cid, b)
    reply = await say(env, cid, text)
    assert "return" not in reply and "वापस" not in reply, reply
    assert day_word in reply or (before and day_word == "Which day"), reply
    assert events(env, ndr) == []


async def test_bare_stop_the_delivery_still_asks_to_confirm_a_return(env):
    ndr, cid = await start(env, language="hinglish")
    assert "wapas bhej" in await say(env, cid, "delivery rok do")
    assert events(env, ndr) == []


# --------------------------------------------------------------------------- 25 Dec evening: mid-chat fixes

WANT_Q = re.compile(r"still want this order|abhi bhi chahiye|अभी भी चाहिए|இன்னும் உங்களுக்கு வேண்டுமா")
DAY_Q = re.compile(r"Which day suits you|kaunsa din|कौन-सा दिन|எந்த நாள்")


@pytest.mark.parametrize("lang,before,text", [
    (None, [], "cancel the delivery tomorrow"), (None, ["tomorrow evening"], "cancel the delivery tomorrow"),
    (None, ["tomorrow evening"], "cancel tomorrow's delivery"),
    ("hinglish", [], "kal ki delivery cancel kar do"), ("hinglish", ["kal shaam"], "kal ki delivery cancel kar do"),
    ("hi", ["कल शाम"], "कल की डिलीवरी रद्द कर दो"), ("ta", ["நாளை மாலை"], "நாளை டெலிவரி கேன்சல் பண்ணுங்க"),
])
async def test_cancel_with_a_day_books_nothing_and_asks_if_they_still_want_it(env, lang, before, text):
    """Live bug found 25 Dec: "kal ki delivery cancel kar do" at "kal shaam, sahi hai?" BOOKED (its "kar do")."""
    ndr, cid = await start(env, language=lang)
    for b in before:
        await say(env, cid, b)
    reply = await say(env, cid, text)
    assert WANT_Q.search(reply), reply
    assert events(env, ndr) == []


async def test_yes_cancel_it_still_confirms_a_return(env):
    ndr, cid = await start(env)
    await say(env, cid, "I already bought it elsewhere, cancel the order")
    await say(env, cid, "Yes, cancel it")
    assert events(env, ndr) == ["RTO_CONFIRMED"]


async def test_hold_the_delivery_at_a_date_confirmation_asks_for_another_day(env):
    ndr, cid = await start(env)
    await say(env, cid, "tomorrow evening")
    assert DAY_Q.search(await say(env, cid, "hold the delivery"))
    assert events(env, ndr) == []


@pytest.mark.parametrize("text,kept", [
    ("Flat 5, Budhwar Peth, Pune 411002", "Flat 5, Budhwar Peth, Pune - 411002"),
    ("Shop 3, Shukrawar Peth, Pune 411002", "Shop 3, Shukrawar Peth, Pune - 411002"),
    ("House 9, Naya Nagar, Mira Road 401107", "House 9, Naya Nagar"),
])
async def test_weekday_and_naya_place_names_stay_in_the_address_and_in_english(env, text, kept):
    ndr, cid = await start(env, "ADDRESS_ISSUE", language="en")
    reply = await say(env, cid, text)
    assert reply.startswith("To confirm the new address:") and kept in reply, reply


@pytest.mark.parametrize("lang,before,text,word", [
    (None, ["tomorrow evening"], "landmark is behind the petrol pump", "behind the petrol pump"),
    ("hinglish", ["kal shaam"], "landmark: sabzi mandi ke peeche", "sabzi mandi ke peeche"),
    (None, ["I will pay online"], "near the big water tank", "water tank"),
])
async def test_a_landmark_while_something_else_is_confirmed_is_confirmed_as_an_address(env, lang, before, text, word):
    """It got "didn't understand"; a whole new address at that point was already confirmed as an address."""
    ndr, cid = await start(env, "COD_NOT_READY" if "online" in before[0] else "CUSTOMER_NOT_REACHABLE", language=lang)
    for b in before:
        await say(env, cid, b)
    reply = await say(env, cid, text)
    assert "1, Test Street" in reply and word in reply, reply
    await say(env, cid, "yes" if lang is None else "haan")
    assert events(env, ndr) == ["ADDRESS_UPDATED"]


@pytest.mark.parametrize("lang,day,text", [
    (None, "thursday", "any time"), (None, "thursday", "whenever, i'm home all day"),
    ("hinglish", "guruvar", "kabhi bhi"), ("hi", "गुरुवार", "कभी भी"), ("ta", "வியாழன்", "எப்ப வேணாலும்"),
])
async def test_any_time_gets_the_first_open_window_proposed(env, lang, day, text):
    ndr, cid = await start(env, language=lang)
    await say(env, cid, day)
    reply = await say(env, cid, text)
    assert re.search(r"9am–12pm|9 se 12|9 से 12|9 முதல் 12", reply), reply
    await say(env, cid, "ok")
    assert env.fake.shipments[ndr["awb"]]["next_attempt"] == {"date": "2026-12-24", "slot": "morning"}


@pytest.mark.parametrize("lang,before,text", [
    (None, [], "not tomorrow"), ("hinglish", [], "kal nahi"), ("hi", [], "कल नहीं"),
    ("ta", [], "நாளை வேண்டாம்"), ("ta", [], "naalaiku venaam"), ("hinglish", ["kal shaam"], "kal nahi"),
    (None, ["tomorrow evening"], "not tomorrow"),
])
async def test_a_refused_day_alone_asks_for_another_day_not_a_return(env, lang, before, text):
    """"kal nahi" (not tomorrow) alone was offered a return; "not tomorrow" got "didn't understand"."""
    ndr, cid = await start(env, language=lang)
    for b in before:
        await say(env, cid, b)
    reply = await say(env, cid, text)
    assert DAY_Q.search(reply) and not re.search("return|wapas|वापस|திருப்பி", reply), reply
    assert events(env, ndr) == []


@pytest.mark.parametrize("text,intent", [
    ("neenga yaaru?", "who_question"), ("yaaru neenga", "who_question"), ("parcel enga irukku?", "where_question"),
    ("enaku venaam, thirupi anupunga", "rto"), ("venaam, thirumbi anuppunga", "rto"),
    ("kaasu illa, online la kattalaama?", "prepaid"), ("cash illa", "no_cash"),
])
def test_tamil_in_english_letters_everyday_words(text, intent):
    assert intent in parse_message(text).intents


def test_tanglish_not_tomorrow_is_a_refused_day_not_a_return():
    p = parse_message("naalaiku venaam")
    assert p.refused_day and "rto" not in p.intents


# --------------------------------------------------------------------------- advisor review of the mid-chat round

@pytest.mark.parametrize("lang,text,shown", [
    (None, "cancel tomorrow, come thursday evening instead", "Thu 24 Dec, evening"),
    ("hinglish", "aaj ki delivery cancel karo, kal shaam bhej do", "kal (Mangalvaar 22 Dec), shaam"),
])
@pytest.mark.parametrize("before", [[], ["tomorrow evening"]])
async def test_cancel_with_a_new_day_confirms_the_new_day(env, lang, text, shown, before):
    ndr, cid = await start(env, language=lang)
    for b in before:
        await say(env, cid, b)
    assert shown in await say(env, cid, text)
    assert events(env, ndr) == []


@pytest.mark.parametrize("lang,text,word", [
    (None, "not today, can I pay online?", "online payment"),
    ("hinglish", "kal nahi, address change karna hai", "poora address"),
])
async def test_a_refused_day_beside_another_request_follows_the_request(env, lang, text, word):
    ndr, cid = await start(env, language=lang)
    assert word in await say(env, cid, text)


@pytest.mark.parametrize("lang,text", [
    (None, "don't come tomorrow"), ("hinglish", "kal mat aana"), ("hi", "कल मत आना"), ("ta", "நாளைக்கு வராதீங்க"),
])
@pytest.mark.parametrize("confirming", [False, True])
async def test_dont_come_tomorrow_never_keeps_tomorrow(env, lang, text, confirming):
    ndr, cid = await start(env, language=lang)
    if confirming:
        await say(env, cid, {None: "tomorrow evening", "hinglish": "kal shaam", "hi": "कल शाम", "ta": "நாளை மாலை"}[lang])
    assert DAY_Q.search(await say(env, cid, text))
    await say(env, cid, "ok")
    assert events(env, ndr) == []


@pytest.mark.parametrize("text", ["மாலை வேண்டாம், காலை வாங்க", "வியாழன் வேண்டாம், புதன் வாங்க", "evening venaam, morning vaanga"])
async def test_a_refused_time_or_day_in_tamil_is_not_a_return(env, text):
    ndr, cid = await start(env, language="ta")
    reply = await say(env, cid, text)
    assert "திருப்பி" not in reply and "return" not in reply, reply


@pytest.mark.parametrize("text", ["mera parcel kis ke paas hai", "paise bhai ke paas hai"])
async def test_who_has_it_or_the_money_is_not_a_landmark(env, text):
    ndr, cid = await start(env, language="hinglish")
    assert "Test Street" not in await say(env, cid, text)


# --------------------------------------------------------------------------- advisor bug check, 25 Dec afternoon

@pytest.mark.parametrize("lang,before,text,refused", [
    ("hi", ["कल शाम"], "कल मत आना", "22 दिसंबर"), (None, ["tomorrow evening"], "don't come tomorrow", "Tue 22 Dec"),
    ("hinglish", [], "kal nahi", "22 Dec"),
    (None, ["tomorrow evening"], "cancel tomorrow's delivery, don't come", "Tue 22"),
])
async def test_a_refused_or_cancelled_day_is_not_offered_back(env, lang, before, text, refused):
    ndr, cid = await start(env, language=lang)
    for b in before:
        await say(env, cid, b)
    reply = await say(env, cid, text)
    if WANT_Q.search(reply):
        reply = await say(env, cid, {"hi": "हाँ", "hinglish": "haan"}.get(lang, "yes"))
    assert DAY_Q.search(reply) and refused not in reply, reply
    assert events(env, ndr) == []


@pytest.mark.parametrize("lang,text", [
    ("hinglish", "kal ki delivery cancel kar do, mat bhejna"), (None, "cancel tomorrow's delivery, don't come"),
    (None, "cancel today and tomorrow"), ("hi", "कल की डिलीवरी कैंसल कर दो, मत भेजना"),
])
async def test_cancel_with_dont_send_never_books_the_cancelled_day(env, lang, text):
    ndr, cid = await start(env, language=lang)
    await say(env, cid, CONF[lang])
    assert WANT_Q.search(await say(env, cid, text))
    await say(env, cid, {"hi": "हाँ", "hinglish": "haan"}.get(lang, "yes"))
    assert events(env, ndr) == []


CONF = {None: "tomorrow evening", "hinglish": "kal shaam", "hi": "कल शाम", "ta": "நாளை மாலை"}


@pytest.mark.parametrize("lang,text,shown", [
    (None, "not in the evening", "morning (9am–12pm) or afternoon"),
    ("hinglish", "shaam ko nahi", "subah (9–12 baje) ya dopahar"),
    ("ta", "மாலை வேண்டாம்", "காலை (9–12 மணி) அல்லது மதியம்"), ("hi", "शाम को नहीं", "सुबह"),
])
async def test_a_refused_time_asks_for_another_time(env, lang, text, shown):
    ndr, cid = await start(env, language=lang)
    await say(env, cid, CONF[lang])
    reply = await say(env, cid, text)
    assert shown in reply and "4–7" not in reply and "4pm–7pm" not in reply, reply  # the evening is not offered
    assert events(env, ndr) == []


@pytest.mark.parametrize("text", ["mobile shop ke paas", "Metro cash and carry ke saamne"])
async def test_shop_names_with_money_or_phone_words_are_still_landmarks(env, text):
    ndr, cid = await start(env, language="hinglish")
    await say(env, cid, "kal shaam")
    reply = await say(env, cid, text)
    assert text in reply and "Test Street" in reply, reply
    await say(env, cid, "haan")
    assert events(env, ndr) == ["ADDRESS_UPDATED"]


@pytest.mark.parametrize("street,saved", [
    ("mg road, indiranagar", "flat 12, mg road, indiranagar"), ("indiranagar", "flat 12, indiranagar"),
    ("yes", "flat 12"),
])
async def test_a_house_number_alone_asks_once_for_the_street(env, street, saved):
    ndr, cid = await start(env, "ADDRESS_ISSUE")
    for t in ["the address is wrong", "flat 12"]:
        await say(env, cid, t)
    assert "Which street and area is flat 12 in?" in await say(env, cid, "560038")
    assert "Is that correct?" in await say(env, cid, street)
    await say(env, cid, "yes")
    assert events(env, ndr) == ["ADDRESS_UPDATED"]
    assert env.fake.shipments[ndr["awb"]]["address"]["line1"] == saved
