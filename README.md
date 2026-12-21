# Dellivery NDR Rescue

An AI agent that reaches every cash-on-delivery customer whose delivery failed (an **NDR**, non-delivery report) within 30 minutes. It chats with them in their language (English, Hindi, Hinglish, Tamil), agrees on a fix and writes that one outcome back to Dellivery's TMS before the parcel is sent back to the brand (**RTO**, return to origin). The fix can be a new delivery slot, a corrected address, a switch to prepaid or a confirmed return. The NDR desk watches every conversation live and can take any of them over.

> Status: **Day 1 of 5**. The TMS client, data model, health check and deploy pipeline are done. See [`docs/PLAN.md`](docs/PLAN.md) for the 5-day plan, [`docs/discovery.md`](docs/discovery.md) for the discovery note and [`ARCHITECTURE.md`](ARCHITECTURE.md) for the design.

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
pytest -q                               # 27 tests, including TMS fault injection (no network)
```

To get a TMS sandbox key and smoke-test the real sandbox (read-only, walks all pages under the rate limit):

```bash
curl -s -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants \
  -H 'Content-Type: application/json' -d '{"name":"local-dev"}'      # put api_key into .env as TMS_API_KEY
TMS_API_KEY=... python -m scripts.tms_smoke
```

All configuration is listed in [`.env.example`](.env.example). Never commit `.env`. It is in `.gitignore`, and gitleaks runs in pre-commit and in CI.

### Deploy (Render)

1. In Render, go to **New → Blueprint** and pick this repo. [`render.yaml`](render.yaml) creates the Docker web service and the Postgres database, both in the Singapore region.
2. Set the two secret env vars Render asks for: `TMS_API_KEY` and `ANTHROPIC_API_KEY`. `SESSION_SECRET` and `PII_HASH_SALT` are generated automatically.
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
| M3 | Multilingual agent (en / hi / hinglish / ta), confirm, one reminder, polite close | ⬜ planned |
| M4 | Write-back plus a chronological timeline for each shipment | ⬜ planned |
| M5 | Ops console: list, filters, conversation view, takeover, metrics | ⬜ planned |
| M6 | PII masking, no false promises, STOP opt-out | ⬜ planned |
| G1 | Eval harness on the 300 sample conversations, plus INR per rescue | ⬜ planned |
| G2 | Brand settings: tone, allowed actions, languages | ⬜ planned |
| Bonus | Pincode coverage check · replies in Tamil and Hindi script · (stretch) voice call after no reply | ⬜ planned |

---

## Repository layout

```
app/            FastAPI backend
  tms/          TMS client: rate limiter, retry/backoff, pagination, idempotent writes   (Day 1)
  models.py     Data model (ARCHITECTURE §6). Alembic migrations live in alembic/        (Day 1)
  logging_setup.py  Log filter that masks phones, pincodes, e-mails and keys            (Day 1)
  agent/, ingest/, api/   Conversation engine, poller and webhook, routes                (Days 2-4)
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
| 2026-12-21 | Claude Code | Day 1: wrote the discovery note, the FastAPI skeleton, the data model and migration, the TMS client (limiter, backoff, idempotency), the fake TMS with fault injection and its tests, the Dockerfile and Render blueprint, and CI. Ran the client against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Checked the plan against the problem PDF and fixed 8 gaps (metric wording, slot windows, openers, demo script). | Reviewed by me |
| 2026-12-21 | Claude Code | Read the brief, transcript and problem PDF. Profiled the pilot data. Probed the TMS sandbox (pagination cap, idempotency replay, validation errors). Drafted README, ARCHITECTURE and PLAN. | Reviewed and edited by me |
