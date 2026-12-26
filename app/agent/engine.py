"""The conversation state machine (ARCHITECTURE.md section 4).

States: OPENED -> COLLECTING -> CONFIRMING -> RESOLVED, plus WRITE_PENDING, HANDED_OFF,
CLOSED_POLITE, OPTED_OUT and SUPERSEDED.

Besides customer messages, the scheduler (app/jobs.py) drives three entry points: one reminder
after silence, a no-reply handoff after more silence (the bot keeps control, so a late reply is
still answered), and the retry of a TMS write that was parked in the outbox.

Each customer message is read (rules first, the LLM only if the rules understood nothing) and merged
into a *draft outcome*: one of reattempt, address, prepaid or rto. The engine asks for what is
missing, validates it (IST date window, Sunday, slot still open today, 6-digit and serviceable
pincode), repeats the full outcome back, and writes to the TMS only after an explicit "yes".
Corrections during confirmation ("no, evening instead") update the draft and confirm again, so the
TMS only ever sees the final, corrected outcome, once.

`state_data` (JSON on the conversation) holds the working memory:
  {"pending": <question we are waiting on>, "draft": {...}, "pin_ok": <last serviceable pincode>}
"""

import copy
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import templates as tpl
from app.agent.brand import DEFAULT_RULES, BrandRules
from app.agent.dates import (
    SLOTS,
    SlotWindow,
    bookable_days,
    check_day,
    next_bookable_day,
    resolve_day_of_month,
    resolve_offset,
    resolve_weekday,
    slot_available,
    today_ist,
)
from app.agent.llm import LLMExtractor
from app.agent.nlu import (
    FILLER_WHOLE,
    HOUSE_ONLY,
    Parse,
    city_for_pincode,
    english_words,
    looks_like_address,
    more_street,
    parse_message,
    read_street,
)
from app.agent.writeback import WriteOutcome, perform_write
from app.models import NDR, Conversation, LLMCall, OptOut, TimelineEvent
from app.security import keyed_hash
from app.tms import TMSAuthError, TMSClient, TMSRejected, TMSUnavailable

log = logging.getLogger("agent.engine")

ACTIVE_STATES = ("OPENED", "COLLECTING", "CONFIRMING", "WRITE_PENDING")
# The bot asked something and is waiting on the customer: a reminder (once) and a handoff apply.
WAITING_STATES = ("OPENED", "COLLECTING", "CONFIRMING")
OPENER_PENDING = {
    "CUSTOMER_NOT_REACHABLE": "want",
    "ADDRESS_ISSUE": "address",
    "FUTURE_DELIVERY_REQUESTED": "day",
    "CUSTOMER_REFUSED": "choice",
    "COD_NOT_READY": "choice_cod",
}
MAX_UNCLEAR = 3
MAX_OFF_TOPIC = 3


@dataclass
class TurnContext:
    session: AsyncSession
    tms: TMSClient
    conv: Conversation
    ndr: NDR
    now: datetime
    windows: dict[str, SlotWindow]
    llm: LLMExtractor | None = None
    opt_out_scope: str = "phone"
    brand: BrandRules = DEFAULT_RULES  # the brand's tone, allowed outcomes and reply languages (G2)


def opt_out_subject(ndr: NDR, scope: str) -> str:
    """The hash an opt-out is stored under: the phone (production) or the AWB (sandbox demo)."""
    if scope == "phone" and ndr.phone_hash:
        return ndr.phone_hash
    return keyed_hash(f"awb:{ndr.awb}")


class Turn:
    """One bot turn: reads and updates the conversation, returns the messages to send."""

    def __init__(self, ctx: TurnContext):
        self.answered = False
        self.bare_ack = False
        self.filler = False
        self.ctx = ctx
        self.conv = ctx.conv
        self.ndr = ctx.ndr
        self.sd: dict[str, Any] = copy.deepcopy(ctx.conv.state_data or {})
        self.draft: dict[str, Any] = self.sd.get("draft") or {}
        self.out: list[str] = []

    # ------------------------------------------------------------------ helpers

    @property
    def lang(self) -> str:
        # conv.language keeps what the customer writes (for metrics); replies use the closest language
        # the brand allows.
        return self.ctx.brand.reply_language(self.conv.language)

    @property
    def rules(self) -> BrandRules:
        return self.ctx.brand

    @property
    def pending(self) -> str | None:
        return self.sd.get("pending")

    def say(self, key: str, **params: object) -> None:
        if key.startswith("info."):
            self.answered = True  # this turn answered a question: no "didn't understand" after it
        self.out.append(tpl.render(self._variant(key), self.lang, **params))

    def _variant(self, key: str) -> str:
        """The brand's version of a template: without the outcomes it switched off, in its tone."""
        off = [f"no_{a}" for a in ("prepaid", "rto") if not self.rules.allows(a)]
        for candidate in ([".".join([key, *off])] if len(off) > 1 else []) + [f"{key}.{o}" for o in off]:
            if candidate in tpl.T:
                key = candidate
                break
        toned = f"{key}.{self.rules.tone}"
        return toned if toned in tpl.T else key

    def _adapt_pending(self, pending: str) -> str:
        """Without prepaid, the cash-on-delivery question becomes the plain one; without RTO, the
        'again or return?' question becomes 'do you still want it?' (yes books, no goes to ops)."""
        if pending == "choice_cod" and not self.rules.allows("prepaid"):
            pending = "choice"
        if pending == "choice" and not self.rules.allows("rto"):
            pending = "want"
        return pending

    def event(self, type_: str, actor: str = "bot", **payload: object) -> None:
        self.ctx.session.add(TimelineEvent(awb=self.ndr.awb, ndr_id=self.ndr.ndr_id, at=self.ctx.now,
                                           type=type_, actor=actor, payload=dict(payload)))

    def save(self) -> list[str]:
        self.sd["draft"] = self.draft
        self.conv.state_data = self.sd  # a new object, so SQLAlchemy sees the change
        # Templates are whole sentences; send one chat message per turn.
        return [" ".join(self.out)] if self.out else []

    def _today(self) -> date:
        return today_ist(self.ctx.now)

    def day_text(self, iso: str) -> str:
        return tpl.day_label(date.fromisoformat(iso), self._today(), self.lang)

    def days_text(self) -> str:
        days = bookable_days(self.ctx.now, self.ctx.windows)
        refused = set(self.sd.get("not_days") or [])
        days = [d for d in days if d.isoformat() not in refused] or days  # "kal mat aana": tomorrow is not offered
        return tpl.join_or([tpl.day_label(d, self._today(), self.lang) for d in days], self.lang)

    def address_city(self) -> str:
        """The city for the new address: the one the customer named; else the NDR's own city if the new
        pincode is in the same postal district; else the city that pincode belongs to; else the NDR's city."""
        d, ndr_address = self.draft, self.ndr.address or {}
        ndr_city = ndr_address.get("city") or ""
        if d.get("city"):
            return d["city"]
        pincode = d.get("pincode") or ""
        if ndr_city and pincode[:3] == str(ndr_address.get("pincode") or "")[:3]:
            return ndr_city
        return city_for_pincode(pincode) or ndr_city

    def address_text(self) -> str:
        return tpl.address_text(self.draft["line1"], self.draft.get("landmark"), self.address_city(),
                                self.draft["pincode"], self.lang)

    def _say_address_on_file(self) -> None:
        a = self.ndr.address or {}
        line1, pincode = str(a.get("line1") or "").strip(), str(a.get("pincode") or "").strip()
        if line1 and pincode:
            self.say("info.address_on_file", address=tpl.address_text(line1, a.get("landmark") or None,
                                                                      a.get("city") or None, pincode, self.lang))
        else:
            self.say("info.address_unknown")

    def item_text(self) -> str:
        names = [f"{i.get('qty', 1)} x {i.get('name')}" if int(i.get("qty", 1) or 1) > 1 else str(i.get("name"))
                 for i in (self.ndr.items or [])]
        return ", ".join(names) or "-"

    # ------------------------------------------------------------------ questions

    def ask(self, pending: str) -> None:
        """Ask the question for `pending` and remember that we are waiting on it."""
        pending = self._adapt_pending(pending)
        action = self.draft.get("action")
        if pending == "confirm" and (not action or not self.rules.allows(action)):
            # Nothing left to confirm (the outcome was dropped, or the brand switched it off since the
            # proposal): ask for the outcome again instead of repeating a proposal we may not book.
            self.draft = {}
            self.conv.state = "COLLECTING"
            pending = self._adapt_pending("choice")
        self.sd["pending"] = pending
        if pending == "want":
            self.say("ask.want")
        elif pending == "choice":
            self.say("ask.choice")
        elif pending == "choice_cod":
            self.say("ask.choice_cod")
        elif pending == "address":
            self.say("ask.address")
        elif pending == "address_check":
            self.say("ask.address_check" if self.rules.allows("address") else "ask.address_check.no_address")
        elif pending == "pincode":
            self.say("ask.pincode_missing")
        elif pending == "address_or_rto":
            self.say("ask.address_or_rto")
        elif pending == "day":
            self.say("ask.day", days=self.days_text())
        elif pending == "slot":
            self._ask_slot()
        elif pending == "confirm":
            self._confirm_text()
        elif pending == "change":
            self.say("ask.change")
        else:
            self.sd["pending"] = self._adapt_pending("choice")
            self.say("ask.want" if self.sd["pending"] == "want" else "ask.choice")

    def _ask_slot(self) -> None:
        day = date.fromisoformat(self.draft["date"])
        open_slots = [s for s in SLOTS if slot_available(day, s, self.ctx.now, self.ctx.windows)]
        refused = set(self.sd.get("not_slots") or [])
        open_slots = [s for s in open_slots if s not in refused] or open_slots  # "not in the evening"
        self.sd["pending"] = "slot"
        self.say("ask.slot", day=self.day_text(self.draft["date"]),
                 windows=tpl.windows_list(self.ctx.windows, self.lang, only=open_slots))

    def _confirm_text(self) -> None:
        action = self.draft.get("action")
        self.sd["pending"] = "confirm"
        if action == "reattempt":
            self.say("confirm.reattempt", day=self.day_text(self.draft["date"]),
                     window=tpl.window_phrase(self.ctx.windows[self.draft["slot"]], self.lang))
        elif action == "address":
            self.say("confirm.address", address=self.address_text())
        elif action == "prepaid":
            self.say("confirm.prepaid", amount=self.ndr.cod_amount)
        elif action == "rto":
            self.say("confirm.rto")

    # ------------------------------------------------------------------ entry points

    async def opener(self) -> list[str]:
        reason = self.ndr.reason_code
        key = f"opener.{reason}" if f"opener.{reason}" in tpl.T else "opener.default"
        self.say(key, greeting=tpl.greeting(self.rules.tone, self.lang, self.ndr.customer_name),
                 brand=self.ndr.brand, item=self.item_text(), amount=self.ndr.cod_amount,
                 days=self.days_text(), windows=tpl.windows_list(self.ctx.windows, self.lang))
        self.sd["pending"] = self._adapt_pending(OPENER_PENDING.get(reason, "choice"))
        self.event("CONTACTED", channel=self.conv.channel, language=self.lang)
        return self.save()

    def reminder(self) -> list[str]:
        """The single reminder after silence: what we are holding, then the open question again."""
        self.say("reminder", brand=self.ndr.brand, item=self.item_text())
        self.ask(self.pending or OPENER_PENDING.get(self.ndr.reason_code, "choice"))
        self.conv.reminder_at = self.ctx.now
        self.event("REMINDER_SENT", actor="system")
        return self.save()

    def no_reply_handoff(self) -> list[str]:
        """Still silent after the reminder: put it in the ops queue. No message is sent, and silence is
        not consent: nothing is written. The bot keeps control so a late reply still gets an answer."""
        self.conv.state = "HANDED_OFF"
        self.event("HANDED_OFF", actor="system", reason="no_reply")
        return self.save()

    async def retry_write(self) -> list[str]:
        """Background retry of a write parked in the outbox (the TMS was down when the customer said yes)."""
        if self.conv.state == "WRITE_PENDING":
            await self._execute(record_confirmation=False)
        return self.save()

    async def agent_action(self, action: str, fields: dict[str, Any], actor: str, note: str) -> WriteOutcome:
        """An ops agent books an outcome from the console (after taking over). Same draft, payload and
        outbox row as a bot booking, so a second booking for this NDR is impossible either way. The
        customer gets the usual confirmation only once the TMS has it; a conflict or rejection goes
        back to the agent, not to the customer. Nothing here records a customer confirmation."""
        conv = self.conv
        already_booked = conv.state == "RESOLVED" and conv.final_outcome == action
        was_pending = conv.state == "WRITE_PENDING"
        previous = copy.deepcopy(self.draft)
        self.draft = {"action": action, **fields}
        self.event("AGENT_ACTION", actor=actor, action=action, note=note[:200])
        result = await perform_write(self.ctx.session, self.ctx.tms, self.ndr, action, self._payload(),
                                     self.ctx.now, actor=actor)
        if result.status == "done" and result.replayed and already_booked:
            self.draft = previous
            return result  # a double click: nothing new in the TMS, so nothing new for the customer
        if result.status == "done":
            conv.state, conv.final_outcome, conv.resolved_at = "RESOLVED", action, self.ctx.now
            self.sd["pending"] = None
            key, params = self._done_message(action, result.data or {})
            self.say(key, **params)
            self.event("RESOLVED", actor=actor, action=action)
        elif result.status == "pending" and result.code == "EARLIER_WRITE_UNRESOLVED":
            # The customer's own write is still parked and the TMS cannot tell yet whether it landed.
            # It stays the only write in flight; the agent tries again once it clears.
            self.draft = previous
        elif result.status == "pending":
            conv.state = "WRITE_PENDING"  # the background retry lands it and tells the customer
            self.say("pending.write")
        else:
            # Refused (another outcome is booked) or rejected by the TMS: nothing new was written, so the
            # conversation keeps what it had. Its draft is what the bot repeats back to the customer.
            self.draft = previous
            if was_pending and result.status == "conflict":
                # The parked write had landed after all: finish it as usual (replay, resolve, tell them).
                await self._execute(record_confirmation=False)
            elif was_pending:
                conv.state = "HANDED_OFF"  # nothing is parked any more; ops decides what happens next
                self.event("HANDED_OFF", actor=actor, reason=f"manual_action_rejected_{result.code}")
        return result

    async def handle(self, text: str) -> list[str]:
        conv = self.conv
        if conv.state in ("OPTED_OUT", "SUPERSEDED"):
            return []  # never message an opted-out customer again
        if conv.first_reply_at is None:
            conv.first_reply_at = self.ctx.now
            self.event("CUSTOMER_REPLIED", actor="customer")

        p = parse_message(text)
        if self.pending == "address" or (self.pending == "address_check" and not p.has_schedule):
            read_street(text, p)  # we asked for the street: "14 Brigade Road" is an answer, pincode or not
        d = self.draft
        if (self.pending == "address" and d.get("action") == "address" and d.get("line1") and d.get("pincode")
                and self.sd.get("street_asked") == d["line1"] and HOUSE_ONLY.fullmatch(d["line1"])
                and not (p.pincode or p.bad_pincode or p.has_schedule or p.yes or p.no or "?" in text)
                and not (p.intents - {"address", "landmark_only"}) and re.search(r"[^\W\d_]{2}", text)
                and len(text) <= 100):
            # "flat 12", "560038", then "mg road, indiranagar" (or just "indiranagar"): the street of that house
            rest = (p.line1 if p.line1 and not HOUSE_ONLY.fullmatch(p.line1) else None) or text.strip(" .,।")
            if "landmark_only" in p.intents and not p.line1:
                rest = None  # "near the temple": a landmark, kept as one
            if rest:
                p.line1 = rest if rest.lower().startswith(d["line1"].lower()) else f"{d['line1']}, {rest}"
                p.intents.discard("landmark_only")
                p.landmark, p.city = p.landmark or d.get("landmark"), p.city or d.get("city")
        if (self.pending == "pincode" and d.get("action") == "address" and d.get("line1")
                and not (p.line1 or p.pincode or p.bad_pincode or p.has_schedule or p.yes or p.no)
                and not (p.intents - {"address"}) and more_street(text)):
            # "flat 12", then "mg road, indiranagar": the rest of the street, kept with the house number
            p.line1 = f"{d['line1']}, {more_street(text)}"
            p.landmark, p.city = p.landmark or d.get("landmark"), p.city or d.get("city")
        self.filler = bool(FILLER_WHOLE.match(text))
        if p.language and not (p.language == "en" and conv.language in ("hi", "ta", "hinglish")
                               and english_words(text, p.line1, p.landmark, p.city) < 2):
            conv.language = p.language  # an address or landmark in Latin letters keeps a Hindi/Tamil chat in it

        if "opt_out" in p.intents:
            await self._opt_out()
            return self.save()
        if conv.controller == "human":
            return self.save()  # an agent has taken over: the bot stays silent

        if not p.understood and self.ctx.llm is not None and not looks_like_address(text):
            p = await self._ask_llm(text, p)
            if "opt_out" in p.intents:
                await self._opt_out()
                return self.save()

        if conv.state == "CLOSED_POLITE":
            if "human" in p.intents:
                self._handoff("customer_asked_help")
            elif self._actionable(p):
                conv.state = "COLLECTING"
                await self._dialogue(p)
            return self.save()
        if conv.state == "RESOLVED":
            self._after_resolved(p)
            return self.save()
        if conv.state == "WRITE_PENDING":
            await self._execute(record_confirmation=False)
            return self.save()

        await self._dialogue(p)
        return self.save()

    # ------------------------------------------------------------------ the dialogue

    @staticmethod
    def _actionable(p: Parse) -> bool:
        return bool(p.has_schedule or p.has_address or p.intents & {"reattempt", "address", "prepaid", "rto"})

    async def _dialogue(self, p: Parse) -> None:
        conv = self.conv
        # A bare "ok" to a question that wants details (a day, an address) is not "didn't understand".
        self.bare_ack = (p.yes or p.asked_back or self.filler) and not (
            p.intents or p.has_schedule or p.has_address or p.pincode or p.landmark)
        if "human" in p.intents:
            self._handoff("customer_asked_human")
            return
        if p.intents & {"courier_contact", "pickup"}:
            # The courier's number or a pickup from the hub: the bot cannot arrange either, a person can.
            self._handoff("courier_contact" if "courier_contact" in p.intents else "hub_pickup")
            return
        if "needs_person" in p.intents:
            self._handoff("needs_person_check")  # already received or paid, or a damaged or wrong item
            return
        if "bye" in p.intents and not self._actionable(p):
            self.say("close.bye")  # "ok bye": nothing is booked; the chat stays open for later
            return
        if "abuse" in p.intents and not self._actionable(p):
            conv.state = "CLOSED_POLITE"
            self.event("CLOSED_POLITE", reason="abuse")
            self.say("close.abuse")
            return
        if "discount" in p.intents:
            # Never promise a refund, discount or free delivery. Offer the real options instead.
            self.event("NO_PROMISE", reason="discount_or_refund_requested")
            self.say("nopromise")
            self.sd["pending"] = self._adapt_pending("choice")
            conv.state = "COLLECTING"
            return
        if "off_topic" in p.intents and not self._actionable(p):
            conv.offtopic_count += 1
            if conv.offtopic_count >= MAX_OFF_TOPIC:
                self._handoff("off_topic_repeated")
                return
            self.say("redirect")
            self.ask(self.pending or "choice")
            return
        if "item_question" in p.intents:
            amount_part = (tpl.render("info.cod_amount", self.lang, amount=self.ndr.cod_amount)
                           if (self.ndr.payment_mode or "").upper() == "COD" and self.ndr.cod_amount else "")
            self.say("info.item", items=self.item_text(), amount_part=amount_part)
            if not self._actionable(p) and not (p.yes or p.no):
                self.ask(self.pending or "choice")
                return
        info = False
        if "who_question" in p.intents:
            self.say("info.who", brand=self.ndr.brand, item=self.item_text())
            info = True
        if "where_question" in p.intents:
            self.say("info.where")
            info = True
        if "slots_question" in p.intents:
            self.say("info.slots", windows=tpl.windows_list(self.ctx.windows, self.lang))
            info = True
        if "courier_call_question" in p.intents:
            self.say("info.courier_call")
            info = True
        if "phone_question" in p.intents or p.yes_about == "phone":
            self.say("info.phone")
            info = True
        if "someone_else" in p.intents:
            cod = (self.ndr.payment_mode or "").upper() == "COD" and self.ndr.cod_amount
            self.say("info.someone_else.cod" if cod else "info.someone_else", amount=self.ndr.cod_amount)
            info = True
        if "no_cash" in p.intents and not self._actionable(p) and not p.yes and self.draft.get("action") != "prepaid":
            # "I don't have cash right now": pay online, another day, or return (as the brand allows).
            if self.pending == "confirm" or not self.draft.get("action"):
                self.draft = {}
                self.conv.state = "COLLECTING"
                self.ask("choice_cod" if (self.ndr.payment_mode or "").upper() == "COD" else "choice")
                return
        if info and not self._actionable(p) and not (self.pending == "confirm" and p.yes and p.yes_about is None):
            self.ask(self.pending or "choice")  # ("yes, call me before coming" at the confirmation still books)
            return
        if "complaint" in p.intents:
            # "The courier never came", "nobody called me", "आया ही नहीं": say sorry, then carry on.
            self.say("info.sorry_missed")
            if (self.pending in ("confirm", "change", "address_check") and not (p.has_schedule or p.has_address)
                    and not (p.yes and p.yes_about is None)):
                self.ask(self.pending)
                return
        if "address_question" in p.intents and not (self.pending == "confirm" and p.yes
                                                    and self.draft.get("action") == "address"):
            # "Can you give my address?": show the address on file and ask whether it is right. The draft is
            # untouched, so a "yes" before it ("yes, but confirm the address") is not taken as a booking.
            d = self.draft
            new_details = any(d.get(k) for k in ("line1", "pincode", "bad_pincode"))
            if d.get("action") == "address" and new_details:
                if not (self.pending == "confirm" and p.yes):
                    self.ask(self.pending or "confirm")  # a new address is on its way: repeat our question
                    return
                p.intents.discard("address_question")  # "yes, confirm the address": a yes to the new address
            self._say_address_on_file()
            if self.pending in ("address", "pincode", "address_or_rto") or not d.get("action"):
                # Nothing new collected yet (an address-issue chat starts here): is the address we have right?
                self.draft = {}
                self.conv.state = "COLLECTING"
                self.ask("address_check")
            else:
                self.ask(self.pending or "choice")
            return
        if "coverage_question" in p.intents:
            # Only asked with no outcome, day or address in the message: answer it and repeat our question,
            # leaving the draft as it was (an "ok" in it is not a yes to a proposal).
            self.say("info.coverage")
            self.ask(self.pending or "choice")
            return

        pending = self.pending
        self._remember_refused(p)
        if p.cancel_day:
            # "Cancel tomorrow's delivery", "kal ki delivery cancel kar do": not that day, and maybe not at all.
            # Nothing is booked (it once booked at "Is that correct?", because "kar do" reads as a yes).
            self.draft = {}
            self.ask("want")
            return
        if (p.refused_slot and p.slot is None and not (p.has_day or p.line1 or p.pincode or p.landmark)
                and self.draft.get("action") in (None, "reattempt")
                and not (p.intents - {"reattempt", "complaint", "greeting", "thanks"})):
            # "Not in the evening", "shaam ko nahi", "மாலை வேண்டாம்": another time (it once re-proposed the evening)
            if self.draft.get("slot") == p.refused_slot:
                self.draft.pop("slot")
            self.draft["action"] = "reattempt"
            self.ask("slot" if self.draft.get("date") else "day")
            return
        if p.refused_day and not (p.line1 or p.pincode or p.landmark):
            # "Not tomorrow", "kal nahi", "நாளை வேண்டாம்": another day (it once offered a return). A time
            # already chosen is kept.
            keep = self.draft.get("slot") if self.draft.get("action") == "reattempt" else None
            self.draft = {"action": "reattempt", **({"slot": keep} if keep else {})}
            self.ask("day")
            return
        if p.hold and not p.has_schedule and pending == "confirm":
            # "Hold the delivery" while a date is being confirmed: wait, so which day instead?
            self.draft = {"action": "reattempt"}
            self.ask("day")
            return
        if (pending == "confirm" and p.yes and self.draft.get("action") not in (None, "reattempt")
                and not (p.has_schedule or p.has_address)
                and p.intents & {"reattempt", "address", "prepaid", "rto"} == {"reattempt"}):
            # "haan bhej do" ("yes, send it") at a prepaid or address confirmation is a yes, not a new
            # request for a delivery date.
            p.intents.discard("reattempt")
        no_new_address = not (p.line1 or p.pincode or p.bad_pincode or p.landmark)
        if (pending == "address" and no_new_address and not (p.has_schedule or p.address_ok or self.draft.get("line1"))
                and self._requested_action(p) == "reattempt"):
            # Asked for a new address, the customer answers "nobody called me", "kab aaoge?", "my brother will
            # take it": before any date, check that the address on file is right (the courier could not find it).
            self._say_address_on_file()
            self.draft = {}
            self.ask("address_check")
            return
        if pending != "confirm" and p.address_ok and no_new_address and (
                self.draft.get("action") in (None, "address") and not self.draft.get("line1")):
            # "Same address", "the address is correct": deliver again to the address we have.
            self.draft = {"action": "reattempt"}
            p.yes = False
        if "landmark_only" in p.intents and not (self.draft.get("action") == "address" and self.draft.get("line1")):
            # "Landmark is Apollo pharmacy": the address on file with this landmark, confirmed like any address.
            # Also while a date, payment or return is being confirmed, as a whole new address would be.
            a = self.ndr.address or {}
            if not self.draft.get("line1") and a.get("line1") and a.get("pincode") and self.rules.allows("address"):
                self.draft = {"action": "address", "line1": str(a["line1"]), "pincode": str(a["pincode"]),
                              "city": a.get("city"), "landmark": p.landmark}
                await self._next_step()
                return
        changed = self._merge(p)

        if pending == "address_check" and not changed:
            # The answer to "is that address right?": no means a new address; yes means a day and time.
            if p.no:
                self.draft = {"action": "address"}
                if not self.rules.allows("address"):
                    self._brand_handoff()
                    return
                self.ask("address")
                return
            if p.yes and not self.draft.get("action"):
                self.draft["action"] = "reattempt"

        if pending == "change" and not changed and not p.yes:
            self._unclear()
            return
        if pending == "address_or_rto" and not changed and self.draft.get("action") == "address":
            # Nothing new after "we don't deliver to that pincode: another address, or return?". The street
            # we hold belongs to the pincode we just turned down, so ask for a whole address, not its pincode.
            if p.no:
                self._unclear()
            else:
                self.ask("address")
            return
        if pending == "confirm" and self.draft.get("action"):
            # "ok wait", "not sure", "I'll confirm later" carry a yes-word but are not a yes: nothing is written.
            # Nor are a question ("is my phone number correct?") or a yes about something else ("the address
            # is correct" at a date or return confirmation).
            about_other = p.yes_about is not None and not (
                p.yes_about == "address" and self.draft["action"] == "address")
            yes = p.yes and not (p.hesitant or p.change_request or p.question or about_other
                                 or (p.cancel_word and self.draft["action"] != "rto"))
            if changed:
                await self._next_step()
            elif yes and not self.rules.allows(self.draft["action"]):
                self._brand_handoff()  # the brand switched this outcome off after we proposed it
            elif yes:
                await self._execute()
            elif p.no or p.change_request:
                self.say("ask.change")
                self.sd["pending"] = "change"
                conv.state = "COLLECTING"
            elif (about_other or p.address_ok or p.asked_back or self.answered or p.has_schedule
                  or self._requested_action(p) == self.draft["action"]
                  or p.intents & {"complaint", "thanks", "greeting", "no_cash"}):
                # Answered something else, said thanks, or repeated what we proposed: the same question
                # again, nothing written.
                self.ask("confirm")
            else:
                self._unclear()
            return

        if not self.draft.get("action"):
            if p.yes and pending in ("want", "choice"):
                self.draft["action"] = "reattempt"
            elif p.no and pending in ("want", "day", "slot"):
                if pending == "want":
                    self.draft = {"action": "rto", "reason": "customer_refused"}
                else:
                    self.ask("want")
                    return
            elif "thanks" in p.intents or "greeting" in p.intents:
                self.ask(pending or "choice")
                return
            else:
                self._unclear()
                return
        await self._next_step()

    def _requested_action(self, p: Parse) -> str | None:
        if "rto" in p.intents:
            return "rto"
        if "address" in p.intents:
            return "address"
        if "prepaid" in p.intents:
            return "prepaid"
        if "reattempt" in p.intents or p.has_schedule:
            return "reattempt"
        if (self.pending in ("address", "pincode", "address_or_rto", "address_check")
                and (p.line1 or p.pincode or p.bad_pincode)):
            return "address"  # an address (or just a pincode) given in answer to our address question
        return None

    def _merge(self, p: Parse) -> bool:
        """Fold what this message says into the draft. Returns True if the draft changed."""
        before = copy.deepcopy(self.draft)
        action = self._requested_action(p)
        if action and action != self.draft.get("action"):
            # A new outcome replaces the old draft; address details already given are kept.
            kept = {k: v for k, v in self.draft.items()
                    if k in ("line1", "landmark", "city", "pincode", "bad_pincode")}
            self.draft = {"action": action, **(kept if action == "address" else {})}
        action = self.draft.get("action")
        if action == "reattempt":
            if p.too_far:
                self.draft.pop("date", None)
                self.draft["too_far"] = True
            elif p.has_day:
                day = self._resolve_day(p)
                if day is not None:
                    self.draft["date"] = day.isoformat()
                    self.draft.pop("too_far", None)
                else:
                    self.draft["too_far"] = True
            if p.slot:
                self.draft["slot"] = p.slot
            elif p.any_time and not self.draft.get("slot"):
                self.draft["any_time"] = True  # "any time": we propose the first open window
        elif action == "address":
            if p.line1:
                self.draft["line1"] = p.line1
                self.draft["landmark"] = p.landmark
                self.draft["city"] = p.city  # a new street line brings its own city, or none
            elif p.landmark:
                self.draft["landmark"] = p.landmark
            if p.city and not p.line1:
                self.draft["city"] = p.city
            if p.pincode:
                self.draft["pincode"] = p.pincode
                self.draft.pop("bad_pincode", None)
            elif p.bad_pincode:
                self.draft["bad_pincode"] = p.bad_pincode
                self.draft.pop("pincode", None)
        elif action == "rto":
            if p.did_not_order or not self.draft.get("reason"):
                self.draft["reason"] = "customer_did_not_order" if p.did_not_order else "customer_refused"
        return self.draft != before

    def _remember_refused(self, p: Parse) -> None:
        """Days and times the customer has said no to, so they are not offered back."""
        days = {resolve_offset(o, self.ctx.now).isoformat() for o in p.refused_offsets}
        days |= {resolve_weekday(w, self.ctx.now).isoformat() for w in p.refused_weekdays}
        if p.cancel_day and self.draft.get("action") == "reattempt" and self.draft.get("date"):
            days.add(self.draft["date"])  # "kal ki delivery cancel kar do": tomorrow is not offered again
        if days:
            self.sd["not_days"] = sorted(set(self.sd.get("not_days") or []) | days)
        if p.refused_slot and p.slot is None:
            self.sd["not_slots"] = sorted(set(self.sd.get("not_slots") or []) | {p.refused_slot})
            if self.draft.get("slot") == p.refused_slot and not p.has_day:
                self.draft.pop("slot")

    def _resolve_day(self, p: Parse) -> date | None:
        if p.day_offset is not None:
            return resolve_offset(p.day_offset, self.ctx.now)
        if p.weekday is not None:
            day = resolve_weekday(p.weekday, self.ctx.now)
            if p.next_week and day == self._today():
                day += timedelta(days=7)  # "agle somvar" said on a Monday: next week's
            return day
        if p.day_of_month is not None:
            return resolve_day_of_month(p.day_of_month, self.ctx.now)
        return None

    async def _next_step(self) -> None:
        """Ask for what is missing, or repeat the complete outcome back for a yes."""
        self.conv.state = "COLLECTING"
        action = self.draft.get("action")
        if action and not self.rules.allows(action):
            self._brand_handoff()
            return
        if action == "reattempt":
            await self._next_reattempt()
        elif action == "address":
            await self._next_address()
        elif action in ("prepaid", "rto"):
            self.conv.state = "CONFIRMING"
            self._confirm_text()

    async def _next_reattempt(self) -> None:
        now, windows = self.ctx.now, self.ctx.windows
        days = bookable_days(now, windows)
        if not days:
            self._handoff("no_bookable_day")
            return
        if self.draft.pop("too_far", False):
            self.say("info.too_far", last_day=tpl.day_label(days[-1], self._today(), self.lang))
            self.ask("day")
            return
        if "date" not in self.draft:
            self.ask("day")
            return
        day = date.fromisoformat(self.draft["date"])
        verdict = check_day(day, now)
        if verdict == "too_far":
            self.draft.pop("date")
            self.say("info.too_far", last_day=tpl.day_label(days[-1], self._today(), self.lang))
            self.ask("day")
            return
        if verdict == "past":
            self.draft.pop("date")
            self.ask("day")
            return
        if verdict == "sunday":
            shifted = next_bookable_day(day, now, windows)
            if shifted is None:
                self.draft.pop("date")
                self.say("info.sunday")
                self.ask("day")
                return
            self.say("info.sunday")
            day = shifted
            self.draft["date"] = day.isoformat()
        slot = self.draft.get("slot")
        if slot == "night":
            self.draft.pop("slot")
            first, last = windows["morning"], windows["evening"]
            self.say("info.night", first=_hour_text(first.start_hour, self.lang),
                     last=_hour_text(last.end_hour, self.lang))
            self._ask_slot()
            return
        if slot is None and self.draft.pop("any_time", False):
            refused = set(self.sd.get("not_slots") or [])
            slot = next((s for s in SLOTS if slot_available(day, s, now, windows) and s not in refused), None)
            if slot is not None:
                self.draft["slot"] = slot
        if slot is None:
            self._ask_slot()
            return
        if not slot_available(day, slot, now, windows):
            self.say("info.slot_passed", slot=tpl.slot_name(slot, self.lang))
            if any(slot_available(day, s, now, windows) for s in SLOTS):
                self.draft.pop("slot")
                self._ask_slot()
                return
            nxt = next_bookable_day(day, now, windows)
            if nxt is None:
                self._handoff("no_bookable_day")
                return
            self.draft["date"] = nxt.isoformat()
        self.conv.state = "CONFIRMING"
        self._confirm_text()

    async def _next_address(self) -> None:
        d = self.draft
        if d.get("bad_pincode") and not d.get("pincode"):
            self.sd["pending"] = "pincode"
            self.say("ask.pincode", pin=d["bad_pincode"])
            return
        if not d.get("line1") and not d.get("pincode"):
            self.ask("address")
            return
        if not d.get("pincode"):
            self.ask("pincode")
            return
        if not d.get("line1"):
            self.sd["pending"] = "address"
            self.say("ask.line1", pin=d["pincode"])
            return
        if HOUSE_ONLY.fullmatch(d["line1"]) and not d.get("landmark") and self.sd.get("street_asked") != d["line1"]:
            # "flat 12" and a pincode: once, the street and area (it once saved "flat 12, Bengaluru - 560038")
            self.sd["street_asked"] = d["line1"]
            self.sd["pending"] = "address"
            self.say("ask.street", line1=d["line1"])
            return
        if self.sd.get("pin_ok") != d["pincode"]:
            try:
                check = await self.ctx.tms.check_pincode(d["pincode"])
            except (TMSUnavailable, TMSRejected, TMSAuthError):
                check = None  # cannot check right now; the TMS still rejects an unserviceable write
            if check is not None and not (check.get("valid") and check.get("serviceable")):
                self.event("PINCODE_REJECTED", pincode_valid=bool(check.get("valid")))
                bad = d.pop("pincode")
                if check.get("valid"):
                    self.say("info.not_serviceable", pin=bad)
                    self.ask("address_or_rto")
                else:
                    self.sd["pending"] = "pincode"
                    self.say("ask.pincode", pin=bad)
                return
            if check is not None:
                self.sd["pin_ok"] = d["pincode"]
        self.conv.state = "CONFIRMING"
        self._confirm_text()

    # ------------------------------------------------------------------ outcomes

    def _payload(self) -> dict[str, Any]:
        d, action = self.draft, self.draft["action"]
        if action == "reattempt":
            return {"date": d["date"], "slot": d["slot"],
                    "note": d.get("note") or "Customer confirmed via NDR rescue chat"}
        if action == "address":
            return {"line1": d["line1"], "landmark": d.get("landmark") or "",
                    "city": self.address_city(), "pincode": d["pincode"]}
        if action == "rto":
            return {"reason": d.get("reason", "customer_refused")}
        return {}

    async def _execute(self, record_confirmation: bool = True) -> None:
        action = self.draft.get("action")
        if not action:
            self.ask(self.pending or "choice")
            return
        if record_confirmation:
            self.event("OUTCOME_CONFIRMED", actor="customer", action=action)
        result = await perform_write(self.ctx.session, self.ctx.tms, self.ndr, action, self._payload(), self.ctx.now)
        self._after_write(action, result)

    def _after_write(self, action: str, result: WriteOutcome) -> None:
        conv = self.conv
        if result.status == "done":
            conv.state, conv.final_outcome, conv.resolved_at = "RESOLVED", action, self.ctx.now
            self.sd["pending"] = None
            key, params = self._done_message(action, result.data or {})
            self.say(key, **params)
            self.event("RESOLVED", action=action)
        elif result.status == "pending":
            conv.state = "WRITE_PENDING"
            self.say("pending.write")
        elif result.status == "conflict":
            self._handoff("outcome_conflict", key="resolved.change")
        else:  # rejected by the TMS (4xx)
            conv.state = "COLLECTING"
            if result.code == "BAD_DATE":
                self.draft.pop("date", None)
                self.ask("day")
            elif result.code == "BAD_SLOT":
                self.draft.pop("slot", None)
                self._ask_slot()
            elif result.code == "NOT_SERVICEABLE":
                self.say("info.not_serviceable", pin=self.draft.pop("pincode", ""))
                self.ask("address_or_rto")
            else:
                self._handoff(f"tms_rejected_{result.code}")

    def _done_message(self, action: str, data: dict[str, Any]) -> tuple[str, dict[str, object]]:
        if action == "reattempt":
            return ("done.reattempt", {"day": self.day_text(self.draft["date"]),
                                       "window": tpl.window_phrase(self.ctx.windows[self.draft["slot"]], self.lang)})
        if action == "address":
            return ("done.address", {"address": self.address_text()})
        if action == "prepaid":
            link = data.get("payment_link") or f"https://pay.dellivery.example/{self.ndr.awb}"
            self.draft["link"] = link
            return ("done.prepaid", {"link": link})
        return ("done.rto", {})

    def _after_resolved(self, p: Parse) -> None:
        final = self.conv.final_outcome
        asked = self._requested_action(p)
        if asked == "reattempt" and not p.has_schedule and (p.soft_reattempt or p.question or "complaint" in p.intents):
            asked = None  # "kab aayega?", "my brother will take it" after a booking ask nothing new
        new_details = p.has_schedule or p.has_address
        if asked and (asked != final or new_details):
            self._handoff("change_after_resolved", key="resolved.change")
            return
        if p.intents & {"courier_contact", "pickup", "human"}:
            self._handoff("courier_contact" if "courier_contact" in p.intents else "customer_asked_human")
            return
        if "complaint" in p.intents:
            self.say("info.sorry_missed")
        if "who_question" in p.intents:
            self.say("info.who", brand=self.ndr.brand, item=self.item_text())
        if "bye" in p.intents:
            self.say("close.bye.resolved")
            return
        if "slots_question" in p.intents:
            self.say("info.slots", windows=tpl.windows_list(self.ctx.windows, self.lang))
        if "phone_question" in p.intents:
            self.say("info.phone")
        if "courier_call_question" in p.intents:
            self.say("info.courier_call")
        if "someone_else" in p.intents and final in ("reattempt", "address"):
            cod = (self.ndr.payment_mode or "").upper() == "COD" and self.ndr.cod_amount
            self.say("info.someone_else.cod" if cod else "info.someone_else", amount=self.ndr.cod_amount)
        if "address_question" in p.intents and final != "address":
            self._say_address_on_file()
        if "item_question" in p.intents:
            amount_part = (tpl.render("info.cod_amount", self.lang, amount=self.ndr.cod_amount)
                           if (self.ndr.payment_mode or "").upper() == "COD" and self.ndr.cod_amount else "")
            self.say("info.item", items=self.item_text(), amount_part=amount_part)
            return
        if "thanks" in p.intents:
            self.say("thanks")
            return
        self.say("resolved.already", summary=self._summary())

    def _summary(self) -> str:
        final, d = self.conv.final_outcome, self.draft
        if final == "reattempt" and d.get("date") and d.get("slot"):
            return tpl.render("summary.reattempt", self.lang, day=self.day_text(d["date"]),
                              window=tpl.window_phrase(self.ctx.windows[d["slot"]], self.lang))
        if final == "address" and d.get("line1"):
            return tpl.render("summary.address", self.lang, address=self.address_text())
        if final == "prepaid":
            return tpl.render("summary.prepaid", self.lang, link=d.get("link", ""))
        return tpl.render("summary.rto", self.lang)

    # ------------------------------------------------------------------ guard rails

    def _unclear(self) -> None:
        if self.answered or self.bare_ack:
            self.ask(self.pending or "choice")  # we answered their question; now our open question again
            return
        self.conv.unclear_count += 1
        if self.conv.unclear_count >= MAX_UNCLEAR:
            self._handoff("unclear_repeated")
            return
        self.say("clarify")
        if self.conv.unclear_count == 1:
            self._say_help()  # the first time: who we are and what the customer can ask for
        self.ask(self.pending or "choice")

    def _say_help(self) -> None:
        options = ["day"]
        if self.rules.allows("address"):
            options.append("address")
        if self.rules.allows("prepaid") and (self.ndr.payment_mode or "").upper() == "COD":
            options.append("prepaid")
        if self.rules.allows("rto"):
            options.append("rto")
        options.append("human")
        self.say("clarify.help", brand=self.ndr.brand,
                 options=tpl.join_or([tpl.help_option(o, self.lang) for o in options], self.lang))

    def _brand_handoff(self) -> None:
        """The customer wants an outcome this brand's bot may not book: nothing is written, ops decide."""
        action = self.draft.get("action")
        self.event("BRAND_RULE", action=action, rule="outcome_not_allowed_for_bot")
        self.draft = {}
        if self.pending == "confirm":
            self.sd["pending"] = self._adapt_pending("choice")  # nothing to confirm any more
        self._handoff(f"brand_rule_{action}")

    def _handoff(self, reason: str, key: str = "handoff") -> None:
        self.conv.state, self.conv.controller = "HANDED_OFF", "human"
        self.event("HANDED_OFF", reason=reason)
        self.say(key)

    async def _opt_out(self) -> None:
        """STOP: confirm once, record it, tell the TMS, and never message this customer again."""
        conv, ndr, session = self.conv, self.ndr, self.ctx.session
        subject = opt_out_subject(ndr, self.ctx.opt_out_scope)
        existing = (await session.execute(select(OptOut).where(OptOut.subject_hash == subject))).scalar_one_or_none()
        if existing is None:
            session.add(OptOut(subject_hash=subject, scope=self.ctx.opt_out_scope, at=self.ctx.now,
                               source="customer_stop"))
        conv.state, conv.resolved_at = "OPTED_OUT", self.ctx.now
        self.sd["pending"] = None
        self.event("OPTED_OUT", actor="customer", scope=self.ctx.opt_out_scope)
        await session.commit()
        result = await perform_write(session, self.ctx.tms, ndr, "opt_out", {}, self.ctx.now)
        if result.status != "done":
            log.warning("opt-out for %s recorded locally; TMS write is %s", ndr.ndr_id, result.status)
        self.say("done.optout")

    async def _ask_llm(self, text: str, rules: Parse) -> Parse:
        llm = self.ctx.llm
        assert llm is not None
        res = await llm.extract(text, customer_name=self.ndr.customer_name or "",
                                bot_question=self.pending or "")
        self.ctx.session.add(LLMCall(conversation_id=self.conv.id, model=res.model, input_tokens=res.input_tokens,
                                     output_tokens=res.output_tokens, cache_read_tokens=res.cache_read_tokens,
                                     cost_inr=res.cost_inr, latency_ms=res.latency_ms, created_at=self.ctx.now))
        if res.parse is None:
            return rules
        merged = res.parse
        merged.language = rules.language or merged.language
        return merged


def _hour_text(hour: int, lang: str) -> str:
    if lang == "en":
        return tpl._h12(hour)
    unit = {"hinglish": "baje", "hi": "बजे", "ta": "மணி"}[lang]
    return f"{tpl._h(hour)} {unit}"


async def supersede_active(session: AsyncSession, ndr_id: str, now: datetime) -> None:
    """A new conversation on the same NDR replaces any active one (a repeated eval start)."""
    rows = (await session.execute(
        select(Conversation).where(Conversation.ndr_id == ndr_id, Conversation.state.in_(ACTIVE_STATES))
    )).scalars().all()
    for row in rows:
        row.state = "SUPERSEDED"
        row.resolved_at = now
