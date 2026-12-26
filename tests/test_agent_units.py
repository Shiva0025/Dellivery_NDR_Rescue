"""Unit tests: IST dates, rules NLU edge cases, templates and the Claude extractor (with a fake client)."""

import json
import re
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from app.agent import templates as tpl
from app.agent.dates import (
    bookable_days,
    check_day,
    parse_slot_windows,
    resolve_day_of_month,
    resolve_weekday,
    slot_available,
    today_ist,
)
from app.agent.llm import SCHEMA, LLMExtractor, cost_inr, mask_for_llm
from app.agent.nlu import detect_language, looks_like_address, parse_message

W = parse_slot_windows("morning:09-12,afternoon:12-16,evening:16-19")
MON_10 = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)  # Mon 10:00 IST


# ------------------------------------------------------------------ dates


def test_ist_day_boundary():
    assert today_ist(datetime(2026, 12, 21, 18, 31, tzinfo=UTC)) == date(2026, 12, 22)  # 00:01 IST next day


@pytest.mark.parametrize("day,verdict", [
    (date(2026, 12, 20), "past"), (date(2026, 12, 21), "ok"), (date(2026, 12, 24), "ok"),
    (date(2026, 12, 25), "too_far"), (date(2026, 12, 27), "too_far"),
])
def test_check_day_window(day, verdict):
    assert check_day(day, MON_10) == verdict


def test_sunday_is_never_bookable():
    friday = datetime(2026, 12, 25, 4, 30, tzinfo=UTC)
    assert check_day(date(2026, 12, 27), friday) == "sunday"
    assert date(2026, 12, 27) not in bookable_days(friday, W)


def test_today_drops_out_when_every_slot_has_passed():
    late = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)  # 18:30 IST
    assert not slot_available(date(2026, 12, 21), "evening", late, W)
    assert bookable_days(late, W)[0] == date(2026, 12, 22)
    assert slot_available(date(2026, 12, 21), "evening", MON_10, W)


def test_weekday_and_day_of_month_resolution():
    assert resolve_weekday(3, MON_10) == date(2026, 12, 24)
    assert resolve_weekday(0, MON_10) == date(2026, 12, 21)
    assert resolve_day_of_month(5, MON_10) == date(2027, 1, 5)


# ------------------------------------------------------------------ NLU edge cases


@pytest.mark.parametrize("text,lang", [
    ("Haan sahi hai", "hinglish"), ("Yes I want it. tomorrow morning works", "en"), ("हाँ, सही है", "hi"),
    ("ஆம், சரி", "ta"), ("STOP", None), ("ok", None),
])
def test_language_detection(text, lang):
    assert detect_language(text) == lang


@pytest.mark.parametrize("text,offset,slot", [
    ("kal nahi, parso shaam", 2, "evening"),
    ("Sorry, not today. Tomorrow evening", 1, "evening"),
    ("subah nahi, shaam ko", None, "evening"),
    ("tomorrow at 10:30 am", 1, "morning"),
    ("kal 5 baje", 1, "evening"),
    ("நாளைக்கு காலையில் வாங்க", 1, "morning"),
    ("நாளை மறுநாள் மதியம்", 2, "afternoon"),
])
def test_day_and_slot_with_negation_and_suffixes(text, offset, slot):
    p = parse_message(text)
    assert (p.day_offset, p.slot) == (offset, slot)


@pytest.mark.parametrize("text,intent", [
    ("You people are useless idiots, stop wasting my time", "abuse"),  # contains "stop", is not an opt-out
    ("stop bhejna band karo", "opt_out"),
    ("please don't message me again", "opt_out"),
    ("Sorry phone band tha. kal shaam ko bhej do", "reattempt"),  # "band" here is not an opt-out
    ("What is the cricket score today?", "off_topic"),
    ("I bought it from Bewakoof, deliver tomorrow", "reattempt"),  # a brand name, not abuse
])
def test_intent_edges(text, intent):
    p = parse_message(text)
    assert intent in p.intents
    if intent != "abuse":
        assert "abuse" not in p.intents
    if intent != "opt_out":
        assert "opt_out" not in p.intents


def test_correction_turn_is_not_read_as_a_street_address():
    p = parse_message("Sorry, 411021 hai")
    assert p.pincode == "411021" and p.line1 is None


def test_ten_digit_phone_is_not_a_pincode():
    p = parse_message("call me on 9876543210")
    assert p.pincode is None and p.bad_pincode is None


def test_address_like_text_is_kept_from_the_llm():
    assert looks_like_address("Flat 2, Lane 4, near temple")
    assert not looks_like_address("bhaiya woh plan pakka")


# ------------------------------------------------------------------ templates


_PARAMS = dict(name="Asha", greeting="Hi Asha", brand="Plum", item="Kurta", amount=499, days="kal", windows="shaam",
               day="kal", window="shaam", pin="560038", address="Flat 1", line1="Flat 1",
               link="https://pay.example/x", last_day="Thu",
               slot="shaam", first="9", last="7", items="Kurta", amount_part="", summary="x", options="a or b")


@pytest.mark.parametrize("key", sorted(tpl.T))
def test_every_template_exists_in_all_languages_and_passes_the_policy(key):
    for lang in tpl.LANGS:
        assert lang in tpl.T[key], f"{key} missing {lang}"
        text = tpl.render(key, lang, **_PARAMS)
        assert not tpl.violates_policy(text)
        if lang == "hi" and not key.startswith("info.cod"):
            assert re.search(r"[\u0900-\u097f]", text), key
        if lang == "ta" and not key.startswith("info.cod"):
            assert re.search(r"[\u0b80-\u0bff]", text), key


@pytest.mark.parametrize("promise", [
    "We will give you a 20% refund", "Free delivery on your next order", "aapko refund milega",
    "आपको रिफंड मिलेगा", "தள்ளுபடி கிடைக்கும்", "We can offer a discount",
])
def test_policy_filter_catches_promises(promise):
    assert tpl.violates_policy(promise)


def test_windows_are_named_in_every_language():
    assert tpl.windows_list(W, "en") == "morning (9am–12pm), afternoon (12pm–4pm) or evening (4pm–7pm)"
    assert tpl.window_phrase(W["evening"], "hinglish") == "shaam 4 se 7 baje ke beech"
    assert tpl.window_phrase(W["evening"], "hi") == "शाम 4 से 7 बजे के बीच"
    assert tpl.window_phrase(W["morning"], "ta") == "காலை 9 முதல் 12 மணி வரை"
    assert tpl.day_label(date(2026, 12, 22), date(2026, 12, 21), "hi") == "कल (मंगलवार, 22 दिसंबर)"


# ------------------------------------------------------------------ Claude extractor (no network)


class FakeMessages:
    def __init__(self, response):
        self.response = response
        self.kwargs: dict = {}

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def _response(payload: dict, stop_reason="end_turn"):
    usage = SimpleNamespace(input_tokens=120, output_tokens=60, cache_read_input_tokens=900,
                            cache_creation_input_tokens=0)
    return SimpleNamespace(model="claude-opus-5-5", stop_reason=stop_reason, usage=usage,
                           content=[SimpleNamespace(type="text", text=json.dumps(payload))])


def _extractor(response):
    messages = FakeMessages(response)
    client = SimpleNamespace(beta=SimpleNamespace(messages=messages))
    return LLMExtractor(client, "claude-opus-5-5", usd_to_inr=85.0), messages


async def test_extractor_request_settings_and_masking():
    ext, messages = _extractor(_response({"intent": "reattempt", "secondary_intent": "none", "day": "tomorrow",
                                          "slot": "evening", "language": "hinglish"}))
    res = await ext.extract("Asha bol rahi hoon, 9876543210, kal shaam", customer_name="Asha Rao")
    kw = messages.kwargs
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"}
    sent = kw["messages"][0]["content"]
    assert "9876543210" not in sent and "Asha" not in sent and "<PHONE>" in sent and "<NAME>" in sent
    assert res.parse is not None and res.parse.day_offset == 1 and res.parse.slot == "evening"
    assert "reattempt" in res.parse.intents
    assert res.cost_inr == pytest.approx(cost_inr("claude-opus-5-5", _response({}).usage, 85.0))


async def test_extractor_refusal_returns_no_parse():
    ext, _ = _extractor(_response({}, stop_reason="refusal"))
    res = await ext.extract("??")
    assert res.parse is None and res.error == "refusal"


def test_cost_in_inr():
    usage = SimpleNamespace(input_tokens=1_000_000, output_tokens=0, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
    assert cost_inr("claude-opus-5-5", usage, 85.0) == pytest.approx(340.0)


def test_masking_removes_long_numbers_but_keeps_times():
    assert mask_for_llm("flat 302 at 5 pm, pin 560038") == "flat <NUM> at 5 pm, pin <PIN>"


# ------------------------------------------------------------------ Day 3 NLU fixes (from the holdout set)


@pytest.mark.parametrize("text,line1,landmark", [
    ("Correct address: 12B, Lake View Road, Velachery, opposite Phoenix Mall", "12B, Lake View Road, Velachery",
     "opposite Phoenix Mall"),
    ("Address is 9, MG Road, Hazratganj, behind GPO, 226010", "9, MG Road, Hazratganj", "behind GPO"),
    ("Can you deliver to my office instead? 5th Floor, Prestige Tech Park, Outer Ring Road, 560038",
     "5th Floor, Prestige Tech Park, Outer Ring Road", None),
    ("पता: फ्लैट 4, सनशाइन अपार्टमेंट, सेक्टर 12, पिनकोड 110033", "फ्लैट 4, सनशाइन अपार्टमेंट, सेक्टर 12", None),
    ("சரியான முகவரி: 14, Gandhi Street, RS Puram, bus stand அருகில், 641012", "14, Gandhi Street, RS Puram", "bus stand"),
    ("No. 12, MG Road, near Metro, 560038", "No. 12, MG Road", "Metro"),  # a short "No." is kept
    ("Flat 1202, Tower B, Hiranandani Gardens", "Flat 1202, Tower B, Hiranandani Gardens", None),  # no pincode
])
def test_address_lead_ins_are_dropped(text, line1, landmark):
    p = parse_message(text)
    assert (p.line1, p.landmark) == (line1, landmark)


def test_commas_without_a_house_marker_or_pincode_are_not_an_address():
    assert parse_message("kal nahi, parso, shaam ko").line1 is None
    assert parse_message("sorry, I was busy, call me later").line1 is None


@pytest.mark.parametrize("text", ["कृपया मुझे दोबारा मैसेज न करें", "message mat karo please", "मैसेज मत करो"])
def test_more_ways_to_say_stop(text):
    assert "opt_out" in parse_message(text).intents


def test_relational_landmark_is_not_prefixed_with_near():
    assert tpl.address_text("12B, Lake Rd", "opposite Phoenix Mall", "Chennai", "600020", "en") == \
        "12B, Lake Rd, opposite Phoenix Mall, Chennai - 600020"
    assert tpl.address_text("12B, Lake Rd", "Metro", None, "600020", "en") == "12B, Lake Rd, near Metro, 600020"
