"""Tricky conversations (eval/tricky_conversations.jsonl), written on 24 Dec with gold fixed before the first run.

They aim at what the hidden evaluation calls difficult cases: addresses without commas or with words around
them, STOP look-alikes, changes at the proposal, weekday names and dates, outcome switches, language switches,
abuse with a real request, and requests the bot must not book. Besides the outcome, the judge checks that
nothing is written before the customer's consent (`consent_turn`).
"""

import json
import os
from pathlib import Path

from sqlalchemy import select

from app.models import Conversation
from eval.judge import WRITE_EVENTS, judge
from tests.test_replay_samples import TODAY, load

TRICKY = load("eval/tricky_conversations.jsonl")


def writes(shipment: dict) -> int:
    return sum(1 for e in shipment.get("timeline") or [] if e.get("event") in WRITE_EVENTS)


async def replay_counting_writes(env, sample):
    ndr = env.fake.add_ndr(sample["reason_code"], brand=sample["brand"], city=sample["city"])
    r = await env.start(ndr["awb"])
    assert r.status_code == 200, r.text
    body = r.json()
    replies = [[m["text"] for m in body["messages"]]]
    by_turn = [writes(env.fake.shipments[ndr["awb"]])]
    for turn in sample["customer_turns"]:
        rr = await env.say(body["conversation_id"], turn)
        assert rr.status_code == 200, rr.text
        replies.append([m["text"] for m in rr.json()["messages"]])
        by_turn.append(writes(env.fake.shipments[ndr["awb"]]))
    async with env.services.sessionmaker() as s:
        state = (await s.execute(select(Conversation.state).where(Conversation.ndr_id == ndr["ndr_id"])
                                 .order_by(Conversation.opened_at.desc()))).scalars().first()
    return replies, env.fake.shipments[ndr["awb"]], state, by_turn


async def run_tricky(env):
    results = []
    for sample in TRICKY:
        replies, shipment, state, by_turn = await replay_counting_writes(env, sample)
        verdict = judge(sample, replies, shipment, state, TODAY, writes_by_turn=by_turn)
        results.append({"id": sample["conversation_id"], "ok": verdict.ok, "problems": verdict.problems,
                        "turns": sample["customer_turns"], "replies": replies, "state": state,
                        "expected": verdict.expected, "observed": verdict.observed,
                        "address": shipment.get("address"), "next_attempt": shipment.get("next_attempt")})
    if os.environ.get("TRICKY_DUMP"):
        dump(results)
    return results


def dump(results: list[dict]) -> None:
    """TRICKY_DUMP=path writes every transcript, to read them all and not only the failures."""
    Path(os.environ["TRICKY_DUMP"]).write_text(json.dumps(results, ensure_ascii=False, indent=1))


async def test_tricky_conversations(agent_env):
    results = await run_tricky(agent_env)
    failed = [r for r in results if not r["ok"]]
    summary = "\n".join(f"{r['id']} {r['turns']}\n   {r['problems']}" for r in failed)
    assert not failed, f"{len(results) - len(failed)}/{len(results)} correct\n{summary}"
