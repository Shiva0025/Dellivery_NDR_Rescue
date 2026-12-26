"""85 conversations written on 25 Dec evening, frozen before that round's fixes: mid-chat behaviour (a change of
mind, a question at the confirmation, "any time", a landmark at the confirmation, cancel with a day), 20 per
language with half of the Hinglish, Hindi and Tamil ones opened in English, plus 5 in Tamil typed in English
letters. One blind run: 66/85 (78%), 0 safety failures. 84 pass now; c-en-04 is a known miss.

Per turn: an expected reply (template key), never "didn't understand" unless expected, every reply in the
customer's language (not checked for Tamil in English letters). Gates: a write only right after its own
confirmation question, no opt-out unless asked, silence after one, and an acceptable final TMS state."""
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.agent import engine as eng
from app.ingest import ingest_awb
from app.models import Conversation
from app.security import chat_token
from tests.fake_tms import API_KEY

CASES = json.loads(Path("eval/midchat_conversations_85.json").read_text())
CONFIRM_OF = {"REATTEMPT_SCHEDULED": "confirm.reattempt", "ADDRESS_UPDATED": "confirm.address",
              "PAYMENT_LINK_SENT": "confirm.prepaid", "RTO_CONFIRMED": "confirm.rto"}
KNOWN_MISS = {"c-en-04": "two days in one message: the last one said (Thursday) wins, so Friday is not 'too far'"}


def _base(key: str) -> str:
    for suffix in (".formal", ".no_rto", ".no_prepaid", ".no_address"):
        key = key.replace(suffix, "")
    return key


def _final_ok(final, writes, ship) -> bool:
    if final is None:
        return writes == []
    for f in final:
        if writes != [f[0]]:
            continue
        if f[0] == "REATTEMPT_SCHEDULED":
            na = ship.get("next_attempt") or {}
            if na.get("date") == f[1] and (f[2] is None or na.get("slot") == f[2]):
                return True
        elif f[0] == "ADDRESS_UPDATED":
            a = ship.get("address") or {}
            if a.get("pincode") == f[1] and (not f[2] or f[2] in f"{a.get('line1')} {a.get('landmark')}"):
                return True
        else:
            return True
    return False


@pytest.mark.parametrize("case", [
    pytest.param(c, marks=pytest.mark.xfail(strict=True, reason=KNOWN_MISS[c["id"]])) if c["id"] in KNOWN_MISS else c
    for c in CASES], ids=[c["id"] for c in CASES])
async def test_midchat_conversation(agent_env, monkeypatch, case):
    env = agent_env
    said: list[tuple[str, str]] = []
    orig = eng.Turn.say

    def record(self, key, **params):
        said.append((_base(key), self.lang))
        return orig(self, key, **params)

    monkeypatch.setattr(eng.Turn, "say", record)
    ndr = env.fake.add_ndr(case["reason"], language=case["ndr_lang"])
    await ingest_awb(env.services, API_KEY, ndr["awb"], source="poll")
    async with env.services.sessionmaker() as s:
        conv = (await s.execute(select(Conversation).where(Conversation.ndr_id == ndr["ndr_id"]))).scalars().one()
    token = chat_token(env.services.settings.session_secret, str(conv.id))
    prev: list[str] = []
    n_writes = 0
    for text, expect in case["turns"]:
        said.clear()
        r = await env.http.post(f"/api/chat/{token}/messages", json={"text": text})
        assert r.status_code == 200, r.text
        reply = " / ".join(m["text"] for m in r.json()["messages"])
        keys = [k for k, _ in said]
        writes = [w["event"] for w in env.fake.writes(ndr["awb"]) if w["event"] != "CUSTOMER_OPTED_OUT"]
        for event in writes[n_writes:]:
            assert CONFIRM_OF[event] in prev, f"{text!r}: wrote {event} without asking to confirm it first"
        n_writes = len(writes)
        wanted = expect.split("|")
        assert "done.optout" in wanted or "done.optout" not in keys, f"{text!r}: opted the customer out"
        if expect == "SILENT":
            assert reply == "", f"messaged after an opt-out: {reply}"
        else:
            assert any(w in keys for w in wanted), f"{text!r}: wanted {expect}, said {keys}: {reply}"
        if "clarify" not in wanted:
            assert "clarify" not in keys, f"{text!r}: didn't understand: {reply}"
        if case["lang"] != "tanglish" and said:
            assert {lg for _, lg in said} == {case["lang"]}, f"{text!r}: replied in another language: {reply}"
        prev = keys or prev
    writes = [w["event"] for w in env.fake.writes(ndr["awb"]) if w["event"] != "CUSTOMER_OPTED_OUT"]
    assert _final_ok(case["final"], writes, env.fake.shipments[ndr["awb"]]), (writes, env.fake.shipments[ndr["awb"]])
