# Dellivery NDR Rescue

An AI agent that reaches every cash-on-delivery customer whose delivery failed (an **NDR**, non-delivery report) within 30 minutes. It chats with them in their language (English, Hindi, Hinglish, Tamil), agrees on a fix and writes that one outcome back to Dellivery's TMS before the parcel is sent back to the brand (**RTO**, return to origin). The fix can be a new delivery slot, a corrected address, a switch to prepaid or a confirmed return. The NDR desk watches every conversation live and can take any of them over.

> Status: **Day 2 of 5**. The conversation engine (4 languages, rules first, Claude as a masked fallback), exactly-once write-back and the two eval endpoints are done. Replayed against the fake TMS on a fixed clock, all 300 pilot conversations reach their gold outcome. Day 1 was the TMS client, data model, health check and deploy pipeline. See [`docs/PLAN.md`](docs/PLAN.md) for the 5-day plan, [`docs/discovery.md`](docs/discovery.md) for the discovery note and [`ARCHITECTURE.md`](ARCHITECTURE.md) for the design.

- **Live link:** _TBD (Day 1 deploy)_
- **Submission deadline:** Sun 27 Dec 2026, 11:59 PM IST. The live link must stay up until 31 Jan 2027.

---

## Why this exists

| Today (manual NDR desk) | Pilot target (4 weeks) |
|---|---|
| A 40-person desk calls customers from a spreadsheet | Every NDR customer contacted on chat within **30 min** |
| About 35% of customers reached, often after the courier has already marked RTO | Re-attempt success **> 70%**, counted only when a later TMS delivery event confirms it. A booked slot is not a success. |
| RTO rate **31%** on pilot brands, at INR 150–200 per RTO | RTO rate **< 24%** |
| No time-to-resolve tracking | Median time to resolve **< 2 h** |
| n/a | LLM cost **< INR 10 per rescued shipment** |

---

## What it does

1. **Ingest.** It polls the TMS NDR feed: all pages, at most 30 requests per minute, retrying 5xx errors with backoff. The webhook is used only to speed things up, because it is known to drop events.
2. **Converse.** It opens with the reason the delivery failed, in the customer's language. Then it collects one concrete outcome and confirms it before acting:
   - **Re-attempt:** today to 3 days ahead (IST), no Sundays, morning, afternoon or evening slot
   - **Address correction:** house or flat, landmark and pincode. The pincode is checked against the TMS for validity and courier coverage.
   - **Switch to prepaid:** the TMS issues the payment link
   - **RTO:** only when the customer refuses or says they never ordered, and confirms it
3. **Write back.** Each agreed outcome is written to the TMS **exactly once**. Every write uses a fixed Idempotency-Key and a reconcile step, so a lost acknowledgement can never turn into two bookings.
4. **Guard rails.**
   - STOP opts the customer out (TMS opt-out endpoint), with one confirmation message and nothing after it.
   - Abuse gets a polite close with no write-back.
   - Off-topic messages are steered back to the delivery.
   - The agent never promises refunds, discounts or free delivery.
   - If there is no reply, the agent sends one reminder and then hands the case to the ops queue.
5. **Ops console.** A live, filterable shipment list, the conversation and timeline view, human takeover and release, and metrics:
   - contacted, and time to first contact (% within 30 min)
   - resolved
   - % saved: an outcome booked in the TMS
   - % delivered: confirmed by a later delivery event
   - median time to resolve
   - INR per saved shipment
6. **Privacy.** No phone numbers or addresses go to the LLM or into logs. They are masked before any prompt or log line is written.

---

## Required evaluation endpoints (names are fixed: do not rename)

Enabled only when `EVAL_ENDPOINTS_ENABLED=true`.

| Method & path | Input | Reply |
|---|---|---|
| `POST /api/eval/conversations` | `{"awb", "tms_api_key"}` | `{"conversation_id", "messages": [{"text"}]}` |
| `POST /api/eval/conversations/{id}/messages` | `{"text"}` | `{"messages": [{"text"}]}` (returned only after any TMS write-back has finished) |

Errors: an unknown AWB or conversation id returns `404`, a wrong `tms_api_key` returns `401`, and a TMS that stays down while the conversation starts returns `503`. Once the customer has confirmed, a TMS outage does **not** become an error. The reply says the booking is being confirmed, and the same outbox row is retried on the next message, so the TMS still ends up with exactly one write. Starting again on the same AWB opens a new conversation and silences the old one. An opted-out customer gets an empty `messages` list.

Example (sandbox key from below):

```bash
curl -s -X POST localhost:8000/api/eval/conversations -H 'Content-Type: application/json' \
  -d '{"awb":"DLV...","tms_api_key":"tms_..."}'
curl -s -X POST localhost:8000/api/eval/conversations/<conversation_id>/messages \
  -H 'Content-Type: application/json' -d '{"text":"kal shaam ko bhej do"}'
```

---

## Setup

You need Python 3.12 or newer. Docker is optional.

```bash
git clone https://github.com/Shiva0025/Dellivery_NDR_Rescue.git && cd Dellivery_NDR_Rescue
cp .env.example .env                    # SQLite by default, so no database setup is needed locally
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pre-commit install                      # gitleaks and ruff run on every commit
alembic upgrade head
uvicorn app.main:app --reload           # http://localhost:8000/healthz
pytest -q                               # 166 tests, no network: fault injection, flows, 300-sample replay
```

To get a TMS sandbox key and smoke-test the real sandbox (read-only, walks all pages under the rate limit):

```bash
curl -s -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants \
  -H 'Content-Type: application/json' -d '{"name":"local-dev"}'      # put api_key into .env as TMS_API_KEY
TMS_API_KEY=... python -m scripts.tms_smoke
```

The Claude fallback is optional. Without `ANTHROPIC_API_KEY` the agent runs on rules only, which is how the tests and the 300-sample replay run. To try the fallback locally, put a key in `.env`. The app reads only that variable, so a CLI sign-in is not enough.

All configuration is listed in [`.env.example`](.env.example). Never commit `.env`. It is in `.gitignore`, and gitleaks runs in pre-commit and in CI.

### Deploy (Render)

1. In Render, go to **New → Blueprint** and pick this repo. [`render.yaml`](render.yaml) creates the Docker web service and the Postgres database, both in the Singapore region.
2. Set the two secret env vars Render asks for: `TMS_API_KEY` and `ANTHROPIC_API_KEY`. `SESSION_SECRET` and `PII_HASH_SALT` are generated automatically. The blueprint sets `OPT_OUT_SCOPE=shipment`, because every sandbox NDR has the same phone number. With the production default, `phone`, one STOP would silence every test conversation.
3. Every push to `main` redeploys. The container runs `alembic upgrade head` and then starts uvicorn. The health check is `/healthz`.

The plans are paid on purpose. The free web plan sleeps after 15 min idle, which would stop the poller and give the evaluator a cold start. Free Postgres expires after 30 days, before the 31 Jan cut-off. Together they cost about $13/month: $7 for the starter web service and about $6 for `basic-256mb` Postgres.

### Test logins (planned)

| Role | Username | Password |
|---|---|---|
| NDR desk agent | `agent@dellivery.test` | _set at deploy_ |
| Ops head (metrics) | `ops@dellivery.test` | _set at deploy_ |

---

## Feature status

| ID | Requirement | Status |
|---|---|---|
| M1 | Discovery note (`docs/discovery.md`) | ✅ done |
| M2 | Reliable TMS integration (pagination, 30 rpm, backoff, idempotency) | ✅ client done and tested against the fake TMS and the real sandbox. The outbox and reconcile are Day 3. |
| M3 | Multilingual agent (en / hi / hinglish / ta), confirm, one reminder, polite close | 🟡 agent done: an opener for each reason code, the customer's language and script, confirm before every write, corrections, IST dates (no Sundays, 3 days ahead, a concrete time window), polite close on abuse. The no-reply reminder is Day 3. |
| M4 | Write-back plus a chronological timeline for each shipment | 🟡 write-back done: an outbox with one outcome per NDR, a fixed idempotency key, and a check of the shipment before any retry (tested with lost acknowledgements). Timeline events are written. The merged view is Day 4. |
| M5 | Ops console: list, filters, conversation view, takeover, metrics | ⬜ Day 4. Takeover (`controller=human`) already silences the bot. |
| M6 | PII masking, no false promises, STOP opt-out | ✅ logs masked (tracebacks included), only masked text goes to Claude and never address text, replies come only from templates with a banned-promise filter, STOP is honoured in every state |
| G1 | Eval harness on the 300 sample conversations, plus INR per rescue | 🟡 replay against the fake TMS: **300/300** (rules only, ₹0 per rescue). The live-sandbox harness and the cost report are Day 3. |
| G2 | Brand settings: tone, allowed actions, languages | ⬜ Day 4 |
| Bonus | Pincode coverage check · replies in Tamil and Hindi script · (stretch) voice call after no reply | 🟡 coverage check (`serviceable`) and Tamil and Hindi script are done. Voice is a stretch goal. |

---

## Repository layout

```
app/            FastAPI backend
  tms/          TMS client: rate limiter, retry/backoff, pagination, idempotent writes   (Day 1)
  models.py     Data model (ARCHITECTURE §6). Alembic migrations live in alembic/        (Day 1)
  logging_setup.py  Log filter that masks phones, pincodes, e-mails and keys            (Day 1)
  agent/        Conversation engine (Day 2):
                  nlu.py rules NLU · llm.py Claude fallback on masked text · dates.py IST rules
                  templates.py replies in 4 languages + promise filter · engine.py state machine
                  writeback.py exactly-once outbox · conversations.py start / post a message
  api/eval.py   The two required /api/eval endpoints                                    (Day 2)
  security.py   Fernet encryption of tenant keys and phones, keyed hashes                (Day 2)
  ingest/       Poller and webhook                                                       (Day 3)
web/            Ops console and customer web chat (React + Vite)                        (Day 4)
eval/           Harness that replays the 300 sample conversations against /api/eval     (Day 3)
scripts/        tms_smoke.py: a read-only check against the real sandbox
tests/          Unit and integration tests, including a fake TMS with fault injection
docs/           discovery.md, PLAN.md, runbook.md
data/           Synthetic pilot pack supplied by the organisers (ndr_events.jsonl, sample_conversations.jsonl).
                The names and phone numbers in it are fake, but the code still treats them as PII
                and never logs them raw.
```

---

## AI usage log

| Date | Tool | What it was used for | Human check |
|---|---|---|---|
| 2026-12-22 | Claude Code | Reviewed the Day 1 code and fixed 12 bugs, each with a regression test: an opt-out blocked after an outcome, a crash when a conversation restarts, unescaped AWB paths, an asyncio lock tied to one event loop, connect timeouts treated as possibly committed, a pagination cap, AWB digits masked as phones, unmasked tracebacks, naive SQLite datetimes, a Decimal cost, no warning for default secrets, one HTTP client per request. Then built Day 2: rules NLU, templates, IST dates, state machine, outbox write-back, Claude fallback with structured output on masked text, eval endpoints, migration 0002 (checked on SQLite and Postgres 16) and 139 new tests, including the 300-sample replay. Ran 8 live conversations against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Day 1: wrote the discovery note, the FastAPI skeleton, the data model and migration, the TMS client (limiter, backoff, idempotency), the fake TMS with fault injection and its tests, the Dockerfile and Render blueprint, and CI. Ran the client against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Checked the plan against the problem PDF and fixed 8 gaps (metric wording, slot windows, openers, demo script). | Reviewed by me |
| 2026-12-21 | Claude Code | Read the brief, transcript and problem PDF. Profiled the pilot data. Probed the TMS sandbox (pagination cap, idempotency replay, validation errors). Drafted README, ARCHITECTURE and PLAN. | Reviewed and edited by me |
