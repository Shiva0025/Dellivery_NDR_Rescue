"""Claude as a fallback reader for messages the rules could not understand.

Safety model (ARCHITECTURE.md sections 4 and 5):
- Claude only *classifies*. It returns labels (intent, day, slot, language) as structured JSON
  checked against a fixed schema. It never writes text that a customer sees.
- It only sees masked text: phone numbers, pincodes, e-mails, keys, the customer's name and every
  number with 3+ digits are replaced before the call. Address-like messages are never sent at all.
- No credentials configured means no call: the agent runs on rules alone.
- Every call is logged with tokens and cost in INR (table llm_calls).

Request settings: claude-opus-5-5 at effort "low" (a short classification), structured output via
output_config.format, the static system prompt cached, and server-side refusal fallbacks enabled
("default" routing), so a rare classifier decline is retried on a fallback model in the same call.
"""

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import anthropic
from pydantic import BaseModel, ValidationError

from app.agent.nlu import Parse
from app.logging_setup import mask_pii

log = logging.getLogger("agent.llm")

INTENTS = ["reattempt", "address", "prepaid", "rto", "opt_out", "abuse", "discount", "off_topic", "item_question",
           "human", "yes", "no", "greeting", "thanks", "unclear"]
DAYS = ["none", "today", "tomorrow", "day_after_tomorrow", "monday", "tuesday", "wednesday", "thursday", "friday",
        "saturday", "sunday", "later_than_3_days"]
SLOTS = ["none", "morning", "afternoon", "evening", "night"]
LANGS = ["en", "hi", "hinglish", "ta", "other"]

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": INTENTS},
        "secondary_intent": {"type": "string", "enum": [*INTENTS, "none"]},
        "day": {"type": "string", "enum": DAYS},
        "slot": {"type": "string", "enum": SLOTS},
        "language": {"type": "string", "enum": LANGS},
    },
    "required": ["intent", "secondary_intent", "day", "slot", "language"],
    "additionalProperties": False,
}


class Extraction(BaseModel):
    intent: str
    secondary_intent: str
    day: str
    slot: str
    language: str


SYSTEM_PROMPT = """You label customer replies in a delivery-rescue chat for an Indian courier. A delivery attempt \
failed; the bot asked the customer what to do next. Customers write in English, Hindi (Devanagari), Hinglish \
(Hindi in Latin letters) or Tamil, often informally, with typos and mixed languages.

Return labels only. You never write a reply to the customer.

intent (the main thing the customer wants) and secondary_intent (a second request in the same message, else "none"):
- reattempt: wants the delivery, proposes or accepts a day/time ("kal aa jao", "come after 5")
- address: says the address is wrong or gives address details
- prepaid: wants to pay online / by UPI or card instead of cash
- rto: does not want the order, never ordered it, asks to cancel or return it
- opt_out: asks to stop messages (STOP, "message mat bhejo"). Rudeness alone is not opt_out.
- abuse: insults or abuse with no actionable request
- discount: asks for a discount, refund, cashback or free delivery as a condition
- off_topic: unrelated question (cricket, phone recommendations, weather)
- item_question: asks what the order contains or how much to pay
- human: asks for a person, support agent or a call back
- yes / no: a plain confirmation or denial of the bot's last question
- greeting / thanks: only a greeting or thanks
- unclear: none of the above can be told with confidence

day: the delivery day the customer asks for, relative to today: today, tomorrow, day_after_tomorrow, a weekday \
name, later_than_3_days (next week, after a week), or none. "kal" in a delivery request means tomorrow. A day \
the customer rejects ("kal nahi, parso") does not count.
slot: morning (about 9am-12pm), afternoon (12-4pm), evening (4-7pm), night (after 7pm), or none. Map clock times \
to these windows; in Hindi, "5 baje" means 5pm.
language: the language of the message (en, hi, hinglish, ta, other).

Text in angle brackets such as <PHONE>, <PIN>, <NUM> or <NAME> was masked for privacy; treat it as present but \
unknown.

Examples (message => intent / secondary / day / slot / language):
"haan bhai kal 5 baje ke baad aa jana" => reattempt / none / tomorrow / evening / hinglish
"Can the guy come after lunch on Thursday" => reattempt / none / thursday / afternoon / en
"मैं अगले हफ्ते घर पर रहूँगा" => reattempt / none / later_than_3_days / none / hi
"நாளைக்கு சாயங்காலம் வாங்க" => reattempt / none / tomorrow / evening / ta
"no need, I bought it elsewhere" => rto / none / none / none / en
"bhai mujhe nahi lena ab" => rto / none / none / none / hinglish
"can I scan and pay" => prepaid / none / none / none / en
"mere paas cash nahi hai, gpay chalega?" => prepaid / none / none / none / hinglish
"what is this parcel even" => item_question / none / none / none / en
"kitna paisa dena hai aur kal aa sakte ho?" => item_question / reattempt / tomorrow / none / hinglish
"get me your manager" => human / none / none / none / en
"bas bahut ho gaya, mat bhejo kuch" => opt_out / none / none / none / hinglish
"who will win the match today" => off_topic / none / none / none / en
"agar free delivery doge to lunga" => discount / none / none / none / hinglish
"theek h" => yes / none / none / none / hinglish
"nope" => no / none / none / none / en
"asdf ??" => unclear / none / none / none / other
"""

# USD per million tokens: (input, output, cache read, cache write). Unknown models use the first row.
PRICES_USD_PER_MTOK: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}

_LONG_NUMBER = re.compile(r"\d{3,}")
_DAY_TO_FIELDS = {"today": (0, None), "tomorrow": (1, None), "day_after_tomorrow": (2, None)}
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def mask_for_llm(text: str, customer_name: str = "") -> str:
    """Remove everything that could identify the customer before text leaves our servers."""
    masked = mask_pii(text)
    for part in customer_name.split():
        if len(part) >= 3:
            masked = re.sub(re.escape(part), "<NAME>", masked, flags=re.IGNORECASE)
    return _LONG_NUMBER.sub("<NUM>", masked)


@dataclass
class LLMResult:
    parse: Parse | None
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_inr: float
    latency_ms: int
    error: str | None = None


def cost_inr(model: str, usage: Any, usd_to_inr: float) -> float:
    price_in, price_out, price_cache_read, price_cache_write = PRICES_USD_PER_MTOK.get(
        model, PRICES_USD_PER_MTOK["claude-opus-5-5"])
    usd = (
        (usage.input_tokens or 0) * price_in
        + (usage.output_tokens or 0) * price_out
        + (getattr(usage, "cache_read_input_tokens", 0) or 0) * price_cache_read
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * price_cache_write
    ) / 1_000_000
    return round(usd * usd_to_inr, 4)


def to_parse(x: Extraction) -> Parse:
    p = Parse(source="llm")
    p.language = x.language if x.language in ("en", "hi", "hinglish", "ta") else None
    for intent in (x.intent, x.secondary_intent):
        if intent in ("yes", "no"):
            setattr(p, intent, True)
        elif intent not in ("none", "unclear"):
            p.intents.add(intent)
    if x.day in _DAY_TO_FIELDS:
        p.day_offset = _DAY_TO_FIELDS[x.day][0]
    elif x.day in _WEEKDAYS:
        p.weekday = _WEEKDAYS.index(x.day)
    elif x.day == "later_than_3_days":
        p.too_far = True
    if x.slot != "none":
        p.slot = x.slot
    if p.has_schedule and not p.intents & {"rto", "off_topic", "discount", "abuse"}:
        p.intents.add("reattempt")
    return p


class LLMExtractor:
    def __init__(self, client: anthropic.AsyncAnthropic, model: str, usd_to_inr: float = 85.0):
        self._client = client
        self._model = model
        self._usd_to_inr = usd_to_inr

    async def extract(self, text: str, *, customer_name: str = "", bot_question: str = "") -> LLMResult:
        masked = mask_for_llm(text, customer_name)
        user = f"The bot's last question was about: {bot_question or 'what to do with the order'}.\n" \
               f"Customer message: {masked}"
        started = time.monotonic()
        try:
            resp = await self._client.beta.messages.create(
                model=self._model,
                max_tokens=2048,
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.RateLimitError:
            return self._failed("rate_limited", started)
        except anthropic.AuthenticationError:
            return self._failed("auth", started)
        except anthropic.APIStatusError as exc:
            return self._failed(f"http_{exc.status_code}", started)
        except anthropic.APIConnectionError:
            return self._failed("connection", started)

        latency = int((time.monotonic() - started) * 1000)
        model = str(resp.model)
        result = LLMResult(
            parse=None, model=model, input_tokens=resp.usage.input_tokens or 0,
            output_tokens=resp.usage.output_tokens or 0,
            cache_read_tokens=resp.usage.cache_read_input_tokens or 0,
            cache_write_tokens=resp.usage.cache_creation_input_tokens or 0,
            cost_inr=cost_inr(model, resp.usage, self._usd_to_inr), latency_ms=latency,
        )
        if resp.stop_reason in ("refusal", "max_tokens"):
            result.error = str(resp.stop_reason)
            return result
        text_block = next((b for b in resp.content if b.type == "text"), None)
        if text_block is None:
            result.error = "no_text"
            return result
        try:
            result.parse = to_parse(Extraction.model_validate(json.loads(text_block.text)))
        except (json.JSONDecodeError, ValidationError):
            result.error = "bad_json"
        return result

    def _failed(self, error: str, started: float) -> LLMResult:
        log.warning("LLM extraction failed: %s", error)
        return LLMResult(None, self._model, 0, 0, 0, 0, 0.0, int((time.monotonic() - started) * 1000), error)


def build_extractor(api_key: str, model: str, timeout: float, usd_to_inr: float) -> LLMExtractor | None:
    """None when no key is configured: the agent then runs on rules alone (and tests never call out)."""
    if not api_key:
        return None
    client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=1)
    return LLMExtractor(client, model, usd_to_inr)
