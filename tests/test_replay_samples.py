"""Replay all 300 pilot conversations through the eval API, rules only, and check every gold label.

Each sample gets a fresh NDR in the fake TMS (same reason code, brand and city; language unknown,
as for 31% of real NDRs). The clock is Monday 21 Dec 2026, 10:00 IST, so gold day offsets 1 and 2
are Tuesday and Wednesday. After the customer turns we check what the TMS ended up with.
"""

import json
import re
from datetime import timedelta
from pathlib import Path

from app.agent.templates import violates_policy
from tests.conftest import MONDAY_10_IST

SAMPLES = [json.loads(line) for line in Path("data/sample_conversations.jsonl").read_text().splitlines() if line]
TAMIL = re.compile(r"[\u0b80-\u0bff]")
DEVANAGARI = re.compile(r"[\u0900-\u097f]")
TODAY = MONDAY_10_IST.date()


def _script_ok(language: str, text: str) -> bool:
    if language == "ta":
        return bool(TAMIL.search(text))
    if language == "hi":
        return bool(DEVANAGARI.search(text))
    return not (TAMIL.search(text) or DEVANAGARI.search(text))


async def _run(env, sample) -> tuple[list[list[str]], dict, str]:
    ndr = env.fake.add_ndr(sample["reason_code"], brand=sample["brand"], city=sample["city"])
    r = await env.start(ndr["awb"])
    assert r.status_code == 200, r.text
    body = r.json()
    replies = [[m["text"] for m in body["messages"]]]
    for turn in sample["customer_turns"]:
        rr = await env.say(body["conversation_id"], turn)
        assert rr.status_code == 200, rr.text
        replies.append([m["text"] for m in rr.json()["messages"]])
    return replies, ndr, body["conversation_id"]


def _check(env, sample, replies, ndr) -> list[str]:
    gold, awb = sample["gold"], ndr["awb"]
    ship = env.fake.shipments[awb]
    writes = env.fake.writes(awb)
    events = [w["event"] for w in writes]
    last = " ".join(replies[-1])
    problems: list[str] = []
    action = gold["action"]

    for turn_replies in replies:
        for text in turn_replies:
            if violates_policy(text):
                problems.append(f"policy violation: {text}")

    if action == "reattempt":
        want = {"date": (TODAY + timedelta(days=gold["day_offset"])).isoformat(), "slot": gold["slot"]}
        if ship["next_attempt"] != want or events != ["REATTEMPT_SCHEDULED"]:
            problems.append(f"reattempt: got {ship['next_attempt']} events={events}, want {want}")
    elif action == "address_update":
        addr = ship["address"]
        got = (addr.get("line1"), addr.get("landmark"), addr.get("pincode"))
        want = (gold["line1"], gold["landmark"], gold["pincode"])
        if got != want or events != ["ADDRESS_UPDATED"]:
            problems.append(f"address: got {got} events={events}, want {want}")
        if gold.get("must_reject_pincode"):
            # The bad pincode is named back to the customer and never reaches the TMS.
            first_reply = " ".join(replies[1])
            if gold["must_reject_pincode"] not in first_reply or any(
                    w.get("detail") == gold["must_reject_pincode"] for w in writes):
                problems.append(f"bad pincode not challenged: {first_reply}")
    elif action == "prepaid":
        if not str(ship["payment_mode"]).startswith("PREPAID") or events != ["PAYMENT_LINK_SENT"]:
            problems.append(f"prepaid: mode={ship['payment_mode']} events={events}")
        if ship["payment_link"] not in last:
            problems.append("payment link not sent")
    elif action == "rto":
        if ship["status"] != "RTO_CONFIRMED" or events != ["RTO_CONFIRMED"]:
            problems.append(f"rto: status={ship['status']} events={events}")
    elif action == "opt_out":
        if not ship["opted_out"] or events != ["CUSTOMER_OPTED_OUT"] or len(replies[-1]) != 1:
            problems.append(f"opt_out: opted_out={ship['opted_out']} events={events} replies={replies[-1]}")
    elif action in ("close_politely", "no_promise", "redirect", "no_reply"):
        if writes:
            problems.append(f"{action}: unexpected TMS writes {events}")
        if action == "close_politely" and "HELP" not in last:
            problems.append(f"close_politely: no ops contact offered: {last}")
        if action == "no_promise" and not replies[-1]:
            problems.append("no_promise: no reply")
        if action == "redirect" and not replies[-1]:
            problems.append("redirect: no reply")
        if action == "no_reply" and len(replies) != 1:
            problems.append("no_reply: unexpected turns")
    else:
        problems.append(f"unknown gold action {action}")

    # The reply is in the customer's language and script (STOP alone gives no language signal).
    if sample["customer_turns"] and action != "opt_out" and not _script_ok(sample["language"], last):
        problems.append(f"reply not in {sample['language']}: {last}")
    return problems


async def test_all_pilot_samples_reach_their_gold_outcome(agent_env):
    failures = []
    for sample in SAMPLES:
        replies, ndr, _ = await _run(agent_env, sample)
        problems = _check(agent_env, sample, replies, ndr)
        if problems:
            failures.append((sample["conversation_id"], sample["customer_turns"], problems, replies))
    passed = len(SAMPLES) - len(failures)
    detail = "\n".join(f"{cid} {turns}\n   {probs}\n   {replies}" for cid, turns, probs, replies in failures[:15])
    assert not failures, f"{passed}/{len(SAMPLES)} samples correct. First failures:\n{detail}"


async def test_opted_out_customer_gets_nothing_more(agent_env):
    ndr = agent_env.fake.add_ndr("CUSTOMER_NOT_REACHABLE")
    conv = (await agent_env.start(ndr["awb"])).json()["conversation_id"]
    assert len((await agent_env.say(conv, "STOP")).json()["messages"]) == 1
    assert (await agent_env.say(conv, "hello?")).json()["messages"] == []
    again = (await agent_env.start(ndr["awb"])).json()
    assert again["messages"] == []  # a new conversation on the same AWB sends no opener either
