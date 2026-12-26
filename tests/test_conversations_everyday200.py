"""200 whole conversations written on 25 Dec (50 per language, plus 5 in Tamil typed in English letters),
run through the customer web chat. Set A (35 per language) was run once and then fixed: 92/140 on the first
run. Set B (15 per language) was held back and run once after those fixes: 51/60. All pass now.

Per turn: the bot says one of the expected replies (template keys), never "didn't understand" unless
expected, and every reply is in the customer's language. Gates: a write only right after its confirmation
question, exactly the expected write with the right date, slot, pincode and landmark, no opt-out unless
asked, and silence after an opt-out."""
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.agent import engine as eng
from app.ingest import ingest_awb
from app.models import Conversation
from app.security import chat_token
from tests.fake_tms import API_KEY

CASES = json.loads(Path("eval/everyday_conversations_200.json").read_text())
CONFIRM_OF = {"REATTEMPT_SCHEDULED": "confirm.reattempt", "ADDRESS_UPDATED": "confirm.address",
              "PAYMENT_LINK_SENT": "confirm.prepaid", "RTO_CONFIRMED": "confirm.rto"}
# Sunday 27 Dec is past the last bookable day (Thu 24), so "only until Thu 24" is right too; the two
# pincode questions are the same question (decided after the first run, see the module docstring).
EQUIV = {"info.sunday": ["info.too_far"], "ask.pincode": ["ask.pincode_missing"]}


def _base(key: str) -> str:
    for suffix in (".formal", ".no_rto", ".no_prepaid", ".no_address"):
        key = key.replace(suffix, "")
    return key


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_everyday_conversation(agent_env, monkeypatch, case):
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
        assert "done.optout" in expect or "done.optout" not in keys, f"{text!r}: opted the customer out"
        wanted = expect.split("|")
        wanted += [e2 for e in wanted for e2 in EQUIV.get(e, [])]
        if expect == "SILENT":
            assert reply == "", f"messaged after an opt-out: {reply}"
        elif not ("SILENT" in wanted and reply == "") and expect != "~":
            assert any(w in keys for w in wanted), f"{text!r}: wanted {expect}, said {keys}: {reply}"
        if "clarify" not in wanted and case["lang"] != "tanglish":  # Tamil in English letters: safety only
            assert "clarify" not in keys, f"{text!r}: didn't understand: {reply}"
        if case["lang"] != "tanglish" and said:
            assert {lang for _, lang in said} == {case["lang"]}, f"{text!r}: replied in another language: {reply}"
        prev = keys or prev
    final = case["final"]
    ship = env.fake.shipments[ndr["awb"]]
    writes = [w["event"] for w in env.fake.writes(ndr["awb"]) if w["event"] != "CUSTOMER_OPTED_OUT"]
    if case["lang"] == "tanglish":
        return  # Tamil in English letters: only the gates above (a write needs its confirmation and a yes)
    if final is None:
        assert writes == []
        return
    assert writes == [final[0]]
    if final[0] == "REATTEMPT_SCHEDULED":
        assert ship["next_attempt"] == {"date": final[1], "slot": final[2]}
    if final[0] == "ADDRESS_UPDATED":
        a = ship["address"]
        assert a["pincode"] == final[1] and (not final[2] or final[2] in f"{a.get('landmark')} {a.get('line1')}"), a
