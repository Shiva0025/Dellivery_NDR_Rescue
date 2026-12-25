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
from tests.test_day5_brands import NO_RTO, set_rules, webchat
from tests.test_day5_brands import env as env  # noqa: F401  (fixture)
from tests.test_day5_brands import say as chat_say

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
    reply = await chat_say(env, cid, "hmm")
    assert "didn't understand" in reply and "I can help with" in reply
    assert "returning the order" not in reply and "talking to a person" in reply
    reply = await chat_say(env, cid, "?")
    assert "didn't understand" in reply and "I can help with" not in reply  # once is enough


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
EXPECT = {
    "who": lambda r: "Plum" in r and re.search("support|सपोर्ट|உதவி மையம்", r),
    "confirm": lambda r: re.search(r"Is that correct\?|Kya yeh sahi hai\?|क्या यह सही है\?|இது சரியா\?", r),
    "address_shown": lambda r: "Test Street" in r,
    "nowrite": lambda r: "?" in r,
    "sorry": lambda r: re.search("Sorry about|maafi chahte|माफ़ी चाहते|தவறியதற்கு மன்னிக்கவும்", r),
    "item": lambda r: "Kurta" in r,
    "slots": lambda r: re.search("4pm–7pm|4–7 baje|4–7 बजे|4–7 மணி", r),
    "rto": lambda r: re.search("return|wapas|वापस|திருப்பி", r),
    "written": lambda r: True,
}


@pytest.mark.parametrize("lang,reason,turns,kind", EVERYDAY, ids=[f"{c[0]}-{c[3]}-{i}" for i, c in enumerate(EVERYDAY)])
async def test_everyday_messages_written_after_the_fixes(env, lang, reason, turns, kind):
    """Run once before the fixes that followed them: 30/40 (en 8, hinglish 9, hi 7, ta 6), no early write."""
    ndr, cid = await start(env, reason)
    for text in turns:
        reply = await say(env, cid, text)
    assert EXPECT[kind](reply), reply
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
