# Dellivery NDR Rescue

An AI agent that reaches every cash-on-delivery customer whose delivery failed (an **NDR**, non-delivery report) within 30 minutes. It chats with them in their language (English, Hindi, Hinglish, Tamil), agrees on a fix and writes that one outcome back to Dellivery's TMS before the parcel is sent back to the brand (**RTO**, return to origin). The fix can be a new delivery slot, a corrected address, a switch to prepaid or a confirmed return. The NDR desk watches every conversation live and can take any of them over.

> Status: **planning**. Nothing is built yet. See [`docs/PLAN.md`](docs/PLAN.md) for the 5-day plan and [`ARCHITECTURE.md`](ARCHITECTURE.md) for the design.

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

---

## Setup (planned; filled in as it is built)

```bash
git clone <repo> && cd dellivery-ndr-rescue
cp .env.example .env          # fill in the values below
# backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload
# console
cd web && npm install && npm run dev
```

### `.env.example` (planned keys; never commit real values)

```
DATABASE_URL=postgresql://user:pass@host:5432/ndr
TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net
TMS_API_KEY=                     # create one with POST /v1/sandbox/tenants
ANTHROPIC_API_KEY=
LLM_MODEL=claude-opus-5-5
EVAL_ENDPOINTS_ENABLED=true
REMINDER_AFTER_MINUTES=120       # the live demo deploy uses 2, so the reminder can be seen live
HANDOFF_AFTER_REMINDER_MINUTES=120   # the live demo deploy uses 2
SLOT_WINDOWS=morning:09-12,afternoon:12-16,evening:16-19   # shown to customers, e.g. "evening 4-7 PM"
POLL_INTERVAL_SECONDS=60
SESSION_SECRET=
PII_HASH_SALT=
```

### Test logins (planned)

| Role | Username | Password |
|---|---|---|
| NDR desk agent | `agent@dellivery.test` | _set at deploy_ |
| Ops head (metrics) | `ops@dellivery.test` | _set at deploy_ |

---

## Feature status

| ID | Requirement | Status |
|---|---|---|
| M1 | Discovery note (`docs/discovery.md`) | ⬜ planned |
| M2 | Reliable TMS integration (pagination, 30 rpm, backoff, idempotency) | ⬜ planned |
| M3 | Multilingual agent (en / hi / hinglish / ta), confirm, one reminder, polite close | ⬜ planned |
| M4 | Write-back plus a chronological timeline for each shipment | ⬜ planned |
| M5 | Ops console: list, filters, conversation view, takeover, metrics | ⬜ planned |
| M6 | PII masking, no false promises, STOP opt-out | ⬜ planned |
| G1 | Eval harness on the 300 sample conversations, plus INR per rescue | ⬜ planned |
| G2 | Brand settings: tone, allowed actions, languages | ⬜ planned |
| Bonus | Pincode coverage check · replies in Tamil and Hindi script · (stretch) voice call after no reply | ⬜ planned |

---

## Repository layout (planned)

```
app/            FastAPI backend: api/, agent/, tms/, ingest/, privacy/, models/
web/            Ops console and customer web chat (React + Vite)
eval/           Harness that replays the 300 sample conversations against /api/eval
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
| 2026-12-21 | Claude Code | Checked the plan against the problem PDF and fixed 8 gaps (metric wording, slot windows, openers, demo script). | Reviewed by me |
| 2026-12-21 | Claude Code | Read the brief, transcript and problem PDF. Profiled the pilot data. Probed the TMS sandbox (pagination cap, idempotency replay, validation errors). Drafted README, ARCHITECTURE and PLAN. | Reviewed and edited by me |
