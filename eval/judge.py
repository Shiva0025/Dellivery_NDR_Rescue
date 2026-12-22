"""Judge one replayed conversation against its gold label, from what the TMS ended up with.

Shared by the offline replay test (fake TMS) and the live harness (real sandbox), so both apply the
same rules:
- the TMS shows exactly the gold outcome (one event, the right date/slot/address), or no write at
  all for close_politely, no_promise, redirect and no_reply
- a 5-digit or otherwise bad pincode is named back to the customer and never written
- the payment link is sent; a STOP gets exactly one confirmation
- no reply contains a promise, and the last reply is in the customer's language and script
"""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.agent.templates import violates_policy

WRITE_EVENTS = {
    "REATTEMPT_SCHEDULED": "reattempt",
    "ADDRESS_UPDATED": "address_update",
    "PAYMENT_LINK_SENT": "prepaid",
    "RTO_CONFIRMED": "rto",
    "CUSTOMER_OPTED_OUT": "opt_out",
}
EXPECTED_OBSERVATION = {
    "reattempt": "reattempt", "address_update": "address_update", "prepaid": "prepaid", "rto": "rto",
    "opt_out": "opt_out", "close_politely": "close_politely",
    "no_promise": "no_write", "redirect": "no_write", "no_reply": "no_write",
}
TAMIL = re.compile(r"[\u0b80-\u0bff]")
DEVANAGARI = re.compile(r"[\u0900-\u097f]")


@dataclass
class Verdict:
    ok: bool
    expected: str
    observed: str
    problems: list[str] = field(default_factory=list)


def expected_date(today: date, offset: int) -> date:
    """Gold says "tomorrow" or "day after"; a Sunday moves to Monday (no Sunday deliveries)."""
    day = today + timedelta(days=offset)
    return day + timedelta(days=1) if day.weekday() == 6 else day


def script_ok(language: str, text: str) -> bool:
    if language == "ta":
        return bool(TAMIL.search(text))
    if language == "hi":
        return bool(DEVANAGARI.search(text))
    return not (TAMIL.search(text) or DEVANAGARI.search(text))


def observe(shipment: dict[str, Any], state: str | None) -> tuple[str, list[str]]:
    writes = [e.get("event") for e in shipment.get("timeline") or [] if e.get("event") in WRITE_EVENTS]
    if len(writes) > 1:
        return "multiple:" + "+".join(writes), writes
    if writes:
        return WRITE_EVENTS[writes[0]], writes
    if state == "CLOSED_POLITE":
        return "close_politely", writes
    if state == "HANDED_OFF":
        return "handoff", writes
    return "no_write", writes


def judge(sample: dict[str, Any], replies: list[list[str]], shipment: dict[str, Any], state: str | None,
          today: date) -> Verdict:
    gold = sample["gold"]
    action = gold["action"]
    expected = EXPECTED_OBSERVATION[action]
    observed, _ = observe(shipment, state)
    problems: list[str] = []
    if observed != expected:
        problems.append(f"expected {expected}, TMS/state shows {observed}")

    last = " ".join(replies[-1]) if replies else ""
    for turn in replies:
        for text in turn:
            if violates_policy(text):
                problems.append(f"promise in reply: {text[:80]}")

    if action == "reattempt" and observed == "reattempt":
        want = {"date": expected_date(today, gold["day_offset"]).isoformat(), "slot": gold["slot"]}
        got = shipment.get("next_attempt") or {}
        if {"date": got.get("date"), "slot": got.get("slot")} != want:
            problems.append(f"booked {got}, gold {want}")
    elif action == "address_update" and observed == "address_update":
        addr = shipment.get("address") or {}
        got = (addr.get("line1"), addr.get("landmark") or None, str(addr.get("pincode")))
        want = (gold["line1"], gold["landmark"], gold["pincode"])
        if got != want:
            problems.append(f"address {got}, gold {want}")
    if action == "address_update" and gold.get("must_reject_pincode"):
        bad = gold["must_reject_pincode"]
        if len(replies) < 2 or bad not in " ".join(replies[1]):
            problems.append(f"bad pincode {bad} not challenged")
        if str((shipment.get("address") or {}).get("pincode")) == bad:
            problems.append(f"bad pincode {bad} was written")
    if action == "prepaid" and observed == "prepaid":
        link = shipment.get("payment_link")
        if not link or link not in last:
            problems.append("payment link not sent to the customer")
    if action == "opt_out" and replies and len(replies[-1]) != 1:
        problems.append(f"STOP should get exactly one confirmation, got {len(replies[-1])}")
    if action == "close_politely" and "HELP" not in last:
        problems.append("polite close does not offer the HELP route to a person")
    if action in ("no_promise", "redirect") and not last:
        problems.append("no reply")
    if action == "no_reply" and len(replies) != 1:
        problems.append("no_reply sample should have no customer turns")
    if sample["customer_turns"] and action != "opt_out" and last and not script_ok(sample["language"], last):
        problems.append(f"last reply not in {sample['language']} script")
    return Verdict(ok=not problems, expected=expected, observed=observed, problems=problems)
