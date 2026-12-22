"""Replay conversations through the eval API, rules only, and judge them on what the TMS ended up with.

- data/sample_conversations.jsonl: the 300 pilot conversations. The rules were built from these, so
  100% here is expected.
- eval/holdout_conversations.jsonl: 60 conversations written afterwards with new phrasings (typos,
  "tmrw", gpay, office address, corrections, mixed scripts) and gold fixed before the first run. It
  measures how the rules do on messages they were not built from.

Each conversation gets a fresh NDR in the fake TMS (same reason code, brand and city; language
unknown, as for 31% of real NDRs). The clock is Monday 21 Dec 2026, 10:00 IST. The same judge
(eval/judge.py) is used by the live harness against the real sandbox (eval/run_eval.py).
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Conversation
from eval.judge import judge
from tests.conftest import MONDAY_10_IST


def load(path: str) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


SAMPLES = load("data/sample_conversations.jsonl")
HOLDOUT = load("eval/holdout_conversations.jsonl")
TODAY = MONDAY_10_IST.date()


async def replay(env, sample) -> tuple[list[list[str]], dict, str | None]:
    ndr = env.fake.add_ndr(sample["reason_code"], brand=sample["brand"], city=sample["city"])
    r = await env.start(ndr["awb"])
    assert r.status_code == 200, r.text
    body = r.json()
    replies = [[m["text"] for m in body["messages"]]]
    for turn in sample["customer_turns"]:
        rr = await env.say(body["conversation_id"], turn)
        assert rr.status_code == 200, rr.text
        replies.append([m["text"] for m in rr.json()["messages"]])
    async with env.services.sessionmaker() as s:
        state = (await s.execute(select(Conversation.state).where(Conversation.ndr_id == ndr["ndr_id"])
                                 .order_by(Conversation.opened_at.desc()))).scalars().first()
    return replies, env.fake.shipments[ndr["awb"]], state


async def run_set(env, samples) -> list[tuple[dict, object, list[list[str]]]]:
    failures = []
    for sample in samples:
        replies, shipment, state = await replay(env, sample)
        verdict = judge(sample, replies, shipment, state, TODAY)
        if not verdict.ok:
            failures.append((sample, verdict, replies))
    return failures


def describe(failures, total: int) -> str:
    lines = [f"{total - len(failures)}/{total} correct"]
    for sample, verdict, replies in failures[:20]:
        lines.append(f"{sample['conversation_id']} {sample['customer_turns']}\n   {verdict.problems}\n   {replies}")
    return "\n".join(lines)


async def test_all_pilot_samples_reach_their_gold_outcome(agent_env):
    failures = await run_set(agent_env, SAMPLES)
    assert not failures, describe(failures, len(SAMPLES))


@pytest.mark.parametrize("minimum", [0.95])
async def test_holdout_conversations_written_after_the_rules(agent_env, minimum):
    failures = await run_set(agent_env, HOLDOUT)
    score = 1 - len(failures) / len(HOLDOUT)
    assert score >= minimum, describe(failures, len(HOLDOUT))


async def test_opted_out_customer_gets_nothing_more(agent_env):
    ndr = agent_env.fake.add_ndr("CUSTOMER_NOT_REACHABLE")
    conv = (await agent_env.start(ndr["awb"])).json()["conversation_id"]
    assert len((await agent_env.say(conv, "STOP")).json()["messages"]) == 1
    assert (await agent_env.say(conv, "hello?")).json()["messages"] == []
    again = (await agent_env.start(ndr["awb"])).json()
    assert again["messages"] == []  # a new conversation on the same AWB sends no opener either
