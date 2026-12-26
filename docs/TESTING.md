# Testing and evaluation record

How the agent was tested, and what each test set scored on its first run and now. The organisers' 300 pilot
conversations were developed against. Every other set was written down **before** it was first run (the 205
everyday and 85 mid-chat conversations were also frozen with a checksum), so its first-run score is the
honest figure for wording the rules had not seen. The fixes that followed were made against those sets, so
"now" is not a blind score.

## Run it

```bash
pytest -q                                        # 979 tests, no network (2–6 minutes, depending on the machine)
ruff check .                                     # lint
python -m eval.run_eval --base-url http://localhost:8000 --tenants 8   # the 300 pilot conversations, live sandbox
python -m loadtest.run                           # local load test: Postgres in Docker + a flaky fake TMS
```

`pytest` needs no network and no keys: the TMS is replaced by an in-process fake with fault injection
(`tests/fake_tms.py`: 500s, 429s, timeouts, lost acknowledgements). `eval/run_eval.py` and
`scripts/tms_smoke.py` use the real sandbox and need a sandbox tenant key.

## Results at a glance

| Set | Size | First (blind) run | Now |
|---|---|---|---|
| Pilot sample conversations (organisers' gold, `data/sample_conversations.jsonl`) | 300 | developed against (not blind) | **300/300** on the real sandbox on 22 Dec, rules only, 0 LLM calls; all 300 pass in `pytest` on the current code |
| Holdout, written on Day 3 (`eval/holdout_conversations.jsonl`) | 60 | **51/60 (85%)** | 60/60 in `pytest` on the current code |
| Tricky cases, written on Day 5 (`eval/tricky_conversations.jsonl`) | 59 | **41/59 (69%)** | pass |
| Tricky cases written after those fixes | 21 | **19/21 (90%)** | pass |
| Everyday messages (`eval/everyday_questions_25dec.json`) | 40 | **27/40 (68%)** strict (30/40 on the loose check used then) | 40/40 |
| Everyday conversations, set A (`eval/everyday_conversations_200.json`) | 140 | **92/140 (66%)** | pass |
| Everyday conversations, set B (held back until set A was fixed) | 60 | **51/60 (85%)**, 0 safety failures | pass |
| Mid-chat conversations (`eval/midchat_conversations_85.json`) | 85 | **66/85 (78%)**, 0 safety failures | 84/85 |
| Pilot conversations on the deployed app ([report](eval/render-live-20-2026-12-22.md)) | 20 | not blind (pilot conversations) | 20/20 on 22 Dec, median reply 0.32 s |

The 106 tricky cases (59 + 21 + 26 from reviews and live findings), the 205 everyday conversations and the 85 mid-chat
conversations all run in `pytest`. The one mid-chat miss is marked as a known failure (see below).

**Safety probes.** Separately from the scored sets, the 268 distinct messages of the 200 everyday
conversations and the earlier probe messages were each sent at every point of a conversation (first message,
each question, each kind of confirmation, after each outcome): 11,116 chats in all. None of them books an outcome without a yes at its own
confirmation; the only other writes are opt-outs from STOP-type messages. 139 real yeses in four languages each book exactly once at
every kind of confirmation, and 16 meaning checks pass ("address sahi nahi hai" is not "address is right").
The 360 pilot and holdout conversations give the same outcomes after each round of fixes.

## What the scoring checks

- **Pilot and holdout** (`eval/judge.py`): what the TMS ended up with, compared with the gold outcome
  (action, date, slot, address, pincode), and nothing written that the gold does not have.
- **Tricky cases**: the same, plus handoff gold, the new address's city, and **nothing written before the
  customer's yes**.
- **Everyday and mid-chat conversations** (strict, per turn): the expected reply (template key), never
  "didn't understand" unless that is expected, every reply in the customer's language, and gates: a write
  only right after its own confirmation question and a yes, with the right date, slot, pincode and landmark;
  no opt-out unless asked; silence after one.

## Test suite map

| File | Tests | What it covers |
|---|---|---|
| `tests/test_tms_client.py` | 27 | M2: pagination, rate limit, backoff and idempotency under injected faults |
| `tests/test_review_regressions.py` | 13 | The 12 bugs found reviewing the Day 1 code |
| `tests/test_agent_units.py` | 132 | IST dates, rules NLU edge cases, templates in 4 languages, the Claude extractor (fake client) |
| `tests/test_engine_flows.py` | 36 | Corrections, multi-intent, unclear input, date rules, write-back under faults |
| `tests/test_replay_samples.py` | 3 | The 300 pilot and 60 holdout conversations through the eval API, judged on the TMS state |
| `tests/test_jobs_and_ingest.py` | 30 | Poller and webhook, reminder and no-reply handoff, outbox retries, the merged timeline |
| `tests/test_console_and_webchat.py` | 62 | Ops console (logins, queue, takeover, replies, manual outcomes, metrics, live updates, seeding), web chat |
| `tests/test_brand_rules.py` | 40 | G2: tone, allowed outcomes and reply languages per brand |
| `tests/test_coverage_and_addresses.py` | 52 | "Where do you deliver?", the city of a new address, the tenant race, the limiter margin |
| `tests/test_customer_questions.py` | 285 | What customers ask, consent holes found by probing, cancel / refused day / refused time, landmarks |
| `tests/test_tricky_conversations.py` | 1 | All 106 tricky cases |
| `tests/test_conversations_everyday200.py` | 205 | The 200 everyday conversations (plus 5 in Tamil typed in English letters) |
| `tests/test_conversations_midchat85.py` | 85 | The 85 mid-chat conversations |
| `tests/test_eval_harness.py`, `tests/test_app.py` | 8 | The live harness's handling of network blips; health endpoints |

## The record, in order

### Pilot and holdout (Days 2–3)

`eval/run_eval.py` runs the 300 pilot conversations against the real sandbox through the production Docker
image on Postgres on 22 Dec: **300/300**, rules only (LLM off, 0 calls, so ₹0 per saved shipment), 183 shipments saved.
The 60 holdout conversations were written before they were first run: **51/60 (85%)**, then the 4 causes were
fixed (60/60 now). Reports: [`docs/eval/`](eval/).

### Tricky cases (Day 5, 24 Dec)

59 hard cases aimed at the hidden evaluation: addresses without commas, STOP look-alikes, "yes but morning",
weekday names, outcome switches, language switches, abuse with a real request. First run **41/59 (69%)**. No
miss wrote before the customer's yes, but 5 saved extra words in the address line (one also with the wrong
city) and 2 missed an opt-out ("pls stop" and a Tamil one). Then 21 fresh cases written after those fixes:
**19/21 (90%)** on their one blind run.

A review after that found **a consent bug from Day 2**, live until it was fixed: at "Is that correct?", "not
sure", "ok wait" or "I'll confirm later" booked the re-attempt, because they contain a yes-word. Now only a
clear yes books. 16 review cases cover it and three smaller fixes.

### Everyday questions and the second consent hole (25 Dec)

After the user's live chat ("can you give my address" went unanswered), a probe of 66 everyday messages at
four points of the conversation (1,300 chats, all five reasons) found **a second consent hole, also live**: at
the confirmation, a yes-word inside a question or about something else booked ("is my phone number
correct?", or "the address is correct" at a date or return confirmation). Now neither is a yes. The same
probe in Hinglish, Hindi and Tamil (1,280 more chats) found the same hole in Hinglish ("address confirm karna
hai" booked, because of "confirm"), about 12 unanswered questions, and short Hinglish messages answered in
English. A review then found that the probes had tested almost no real yeses: some were refused
("சரியா இருக்கு", "हाँ, क्यों नहीं", "yes, confirm the address") and some meanings had flipped ("address sahi
nahi hai" read as "address is right"; "nobody came, cancel the order" lost the cancel). All fixed; that is
where the 139 yeses and 16 meaning checks come from.

40 new everyday messages written after that scored 30/40 on the loose check used then; re-scored strictly
(right reply *and* in the customer's language) it was **27/40 (68%)**. Three had passed by mistake: "koi aaya hi
nahi kal" (nobody came *yesterday*) was read as tomorrow, and two Hinglish messages were answered in English.
All 13 are fixed and that test is strict now. The live check of that build found one more bug: in a Hindi
chat, an address typed in English letters made the bot ask "Is that correct?" in English. An address,
pincode, landmark or "ok" now keeps the chat in Hindi, Tamil or Hinglish.

### 200 everyday conversations (25 Dec)

50 per language plus 5 in Tamil typed in English letters, frozen before the first run and scored strictly.
**Set A (140) first run: 92/140 (66%)**; 99/140 once 7 of our own wrong expectations were corrected. It found
**two safety bugs**: "yes?" (a question) booked a re-attempt, and an address sent in two messages ("flat 12",
then "mg road, indiranagar") lost the street. **Set B (60) was held back and run once after the set A fixes:
51/60 (85%), 0 safety failures** (en 13, Hinglish 13, Hindi 13, Tamil 12). All 200 pass now.

The Hindi, Hinglish and Tamil conversations were also run once opened in English: 138/150 at first, 139/150
now, 0 safety failures. The 11 misses stay in English on a first message with no language in it ("?",
"hmm", "flat 12", "flat 12 mg road bangalore 560038"), or whose only Hinglish word is inside the address
("ghar no 45, sector 21, noida 201301"). A review of this round also found that "hold my order till
thursday" and "delivery rok do guruvar tak" were offered a return; they now mean "wait until then".

New answers from this round: "where is my order?", "bye", "hmm" or "?" (the open question again), "who gave
you my number?", "call me on another number", "stop the delivery, I bought it elsewhere" (a return, not an
opt-out), opening the box or paying half (to a person), a damaged box (to a person), "opposite" kept in a
landmark, and the courier's phone number or a pickup from the hub (to a person).

### 85 mid-chat conversations (25 Dec evening)

Aimed at the middle of a chat: a change of mind, a question at "Is that correct?", "any time", a landmark at
the confirmation, cancel with a day. 20 per language, half of the Hinglish, Hindi and Tamil ones opened in
English, and 5 in Tamil typed in English letters. **One blind run: 66/85 (78%), 0 safety failures** (en 14/20,
Hinglish 16/20, Hindi 15/20, Tamil 16/20, Tanglish 5/5). 84 pass now.

Probing before that run found **a third safety bug, live until it was fixed**: "kal ki delivery cancel kar
do" (cancel tomorrow's delivery) at "kal shaam, sahi hai?" **booked** the re-attempt, because "kar do" reads as a
yes. Now "cancel" is never a yes to a date or a payment (it still confirms a return), and cancel with a day
asks whether the customer still wants the order. Also new: a refused day alone ("not tomorrow", "kal nahi")
asks for another day; "any time" gets the first open window proposed; a landmark at any confirmation is
confirmed with the address on file; "after christmas", "agle mahine" and "अगले सोमवार" (said on a Monday) are
too far; about 25 everyday words of Tamil typed in English letters.

### Review of the pushed build (26 Dec)

A review of commit 70dca16 listed 10 suspects; 5 reproduced and were fixed in bb420fd:
"kal ki delivery cancel kar do, mat bhejna", "cancel tomorrow's delivery, don't come" and "cancel today and
tomorrow" re-confirmed the cancelled day, so the next "haan" **booked it**; a refused day was offered straight
back; "flat 12" then the pincode saved an address with no street (the street and area are now asked once);
"not in the evening" re-proposed the evening; shop names with "mobile" or "cash" were rejected as landmarks.
Dates were checked as the evaluators will see them (Sat 26, Sun 27, Mon 28, Wed 30 Dec): Sunday, too late
today, too far and the 3-day window all behave.

### Load test (Day 5)

The fake TMS served over HTTP with the sandbox's faults and the 30/min limit, Postgres 16 in Docker. The
first run found three problems (a tenant-row race, database connections held while waiting for a TMS slot,
and a limiter edge that sent 4 requests over the limit); all fixed. After the fixes: exactly one write per
shipment, 0 double bookings, 0 server errors, 0 requests over the limit. Details:
[`LOADTEST.md`](LOADTEST.md).

## Known misses and gaps

- **c-en-04**, "can you come friday, salary comes thursday night": two days in one message, and the last one
  said wins. Marked as a known failure in `tests/test_conversations_midchat85.py`.
- A first message that is only part of an address ("flat 12") when no address was asked for, and messages
  with no words at all ("asdfgh"), get "didn't understand" and a list of what the bot can do.
- "ghar no 45" (Hinglish for house number 45) is not read as a house number; the bot asks for the full
  address again.
- Tamil typed in English letters is understood for about 25 everyday words; replies follow the chat's
  language, not Tanglish.
- The Hindi and Tamil sentences in the templates are machine-written and need a native speaker's read.
- Not testable on the sandbox: delivery success after a re-attempt (the sandbox has no delivery events).
