# Dellivery NDR Rescue

An AI agent that reaches every cash-on-delivery customer whose delivery failed (an **NDR**, non-delivery report) within 30 minutes. It chats with them in their language (English, Hindi, Hinglish, Tamil), agrees on a fix and writes that one outcome back to Dellivery's TMS before the parcel is sent back to the brand (**RTO**, return to origin). The fix can be a new delivery slot, a corrected address, a switch to prepaid or a confirmed return. The NDR desk watches every conversation live and can take any of them over.

> Status: **Day 3 of 5**. The service now finds NDRs on its own: a poller plus the TMS webhook, with the opener sent on ingest. It also sends one reminder, hands silent customers to ops, and retries parked TMS writes in the background. A live eval harness runs the 300 pilot conversations against the real TMS sandbox (results below). The deploy runs on free tiers (Render's free web service and Neon's free Postgres) with the agent on rules only. Day 2 was the conversation engine and the eval endpoints; Day 1 was the TMS client, data model and deploy pipeline. See [`docs/PLAN.md`](docs/PLAN.md) for the 5-day plan, [`docs/discovery.md`](docs/discovery.md) for the discovery note and [`ARCHITECTURE.md`](ARCHITECTURE.md) for the design.

- **Live link:** https://dellivery-ndr-rescue-n3be.onrender.com (health: [`/healthz`](https://dellivery-ndr-rescue-n3be.onrender.com/healthz); the eval API is enabled). Free Render instance with Neon Postgres, rules only. On the deployed app, 20 pilot conversations scored 20/20 (median reply 0.32 s)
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

Two more routes were added; the required ones are unchanged:

| Method & path | What it is for |
|---|---|
| `GET /api/eval/conversations/{id}` | Read-only view, also behind `EVAL_ENDPOINTS_ENABLED`: the full transcript (including a reminder sent while the customer was silent), the state, the LLM cost, and one timeline merging our events with the TMS `timeline[]`. `?timeline=false` skips the TMS call. |
| `POST /api/webhooks/tms/{token}` | TMS `ndr.created` webhook, registered at start-up when `TMS_API_KEY` and a public URL are set. The body only names an AWB; the NDR is always re-read from the TMS with our own key. |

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
pytest -q                               # 209 tests, no network: fault injection, flows, jobs, 300 + 60 replays
```

To get a TMS sandbox key and smoke-test the real sandbox (read-only, walks all pages under the rate limit):

```bash
curl -s -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants \
  -H 'Content-Type: application/json' -d '{"name":"local-dev"}'      # put api_key into .env as TMS_API_KEY
TMS_API_KEY=... python -m scripts.tms_smoke
```

The Claude fallback is optional, and it is **off on the live deploy** (`LLM_ENABLED=false` in `render.yaml`: there is no API budget). Without `ANTHROPIC_API_KEY` the agent runs on rules only, which is how the tests, the 300-sample replay and the live eval run. To try the fallback locally, put a key in `.env`. The app reads only that variable, so a CLI sign-in is not enough.

All configuration is listed in [`.env.example`](.env.example). Never commit `.env`. It is in `.gitignore`, and gitleaks runs in pre-commit and in CI.

### Deploy (free: Render web service + Neon Postgres)

1. **Database.** Create a free [Neon](https://neon.com) project in Singapore (`aws-ap-southeast-1`). In **Connect**, turn connection pooling off and copy the **direct** connection string (its host has no `-pooler`). Migrations need a direct connection, and one long-running app keeps its own small pool.
2. **Web service.** In Render, go to **New → Blueprint** and pick this repo. [`render.yaml`](render.yaml) creates one free Docker web service in Singapore. Render asks for two secrets: `DATABASE_URL` (the Neon string) and `TMS_API_KEY`. `SESSION_SECRET` and `PII_HASH_SALT` are generated. The blueprint sets `OPT_OUT_SCOPE=shipment`, because every sandbox NDR has the same phone number; with the production default, `phone`, one STOP would silence every test conversation.
3. **Keep it awake.** The app GETs its own public `/livez` every 5 minutes (`KEEP_WARM_MINUTES=5` in `render.yaml`; Render supplies the URL as `RENDER_EXTERNAL_URL`). As a backup, set the repository variable `LIVE_URL` to the Render URL (**Settings → Secrets and variables → Actions → Variables**): [`keep-warm.yml`](.github/workflows/keep-warm.yml) then checks `/livez` hourly and keeps asking for up to 5 minutes until it answers. An external uptime monitor on `/livez` (GET or HEAD, every 5 minutes) is the most dependable backup.
4. Every push to `main` redeploys. The container runs `alembic upgrade head` and then starts uvicorn. Render's health check is `/livez`; `/healthz` also checks the database.

**Why free, and what it costs us:**

| Limit | What we do about it |
|---|---|
| Render's free Postgres expires after 30 days, before the 31 Jan cut-off | The database is on Neon's free plan, which does not expire |
| A free web service sleeps after 15 min without inbound traffic: background jobs (poller, reminders) stop and the next request waits about 50 s for a boot (measured). On 22–23 Dec a wake-up failed outright: Render answered `502` for hours | The app pings its own public `/livez` every 5 minutes, so it does not go to sleep. GitHub's scheduler proved unreliable as the only keep-warm (a 10-minute schedule ran twice in 11 hours), so it is now an hourly backup. Render's 750 free hours a month cover one service around the clock (744 h in a 31-day month), so the console and web chat are served by this same service |
| Neon's free plan has 100 compute-hours a month; a database that never sleeps would use about 186 at the smallest size, then be suspended until the next month (`SQLSTATE 53000`) | The app is quiet when idle: pings and health checks never touch the database, the scheduler only looks when something can be due (plus one look an hour), and the poller remembers the NDRs it has handled |
| No budget for an LLM | Rules only (`LLM_ENABLED=false`) |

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
| M2 | Reliable TMS integration (pagination, 30 rpm, backoff, idempotency) | ✅ client, outbox and reconcile, tested against the fake TMS and the real sandbox. The poller reads every page at start-up and every 30 min, and otherwise only the last pages (about 3 requests a minute), at a lower priority than customer traffic. |
| M3 | Multilingual agent (en / hi / hinglish / ta), confirm, one reminder, polite close | 🟡 agent done: an opener for each reason code, the customer's language and script, confirm before every write, corrections, IST dates (no Sundays, 3 days ahead, a concrete time window), polite close on abuse. One reminder after `REMINDER_AFTER_MINUTES` of silence, then a handoff to ops; nothing is ever written on silence. |
| M4 | Write-back plus a chronological timeline for each shipment | 🟡 write-back done: an outbox with one outcome per NDR, a fixed idempotency key, and a check of the shipment before any retry (tested with lost acknowledgements). A write still pending after the reply is retried in the background with the same key and the customer is told the result. One merged, chronological timeline per shipment (ours plus the TMS `timeline[]`). |
| M5 | Ops console: list, filters, conversation view, takeover, metrics | ⬜ Day 4. Takeover (`controller=human`) already silences the bot. |
| M6 | PII masking, no false promises, STOP opt-out | ✅ logs masked (tracebacks included), only masked text goes to Claude and never address text, replies come only from templates with a banned-promise filter, STOP is honoured in every state |
| G1 | Eval harness on the 300 sample conversations, plus INR per rescue | ✅ `eval/run_eval.py` against the real sandbox, through the production Docker image on Postgres: **300/300** (rules only: LLM off, 0 calls, so ₹0 per saved shipment; 183 shipments saved). Holdout of 60 conversations written later: 60/60 live now, but **51/60 (85%) on the first, blind run**: the fixes were made against it, so 85% is the honest figure for unseen phrasing. Reports in [`docs/eval/`](docs/eval/). |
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
  ingest.py     NDR poller (tail + full sweep) and webhook ingestion; opener on ingest     (Day 3)
  jobs.py       Background loops: reminder, no-reply handoff, outbox retries, poller      (Day 3)
  api/webhooks.py  TMS webhook receiver                                                  (Day 3)
web/            Ops console and customer web chat (React + Vite)                        (Day 4)
eval/           Live harness (run_eval.py), the shared judge, and 60 holdout conversations (Day 3)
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
| 2026-12-22 | Claude Code | Moved the deploy to free tiers after the budget went to zero: Render's free web service kept warm by a ping, Neon's free Postgres (Render's expires in 30 days), rules only. Set up the Neon CLI and project, ran the migrations on Postgres 18, and measured that an idle pooled connection does not keep Neon awake. Made the background jobs send no SQL when idle so the database can sleep within the free quota, with tests that count SQL statements. | Reviewed by me |
| 2026-12-22 | Claude Code | Day 3: built the poller (feed order probed on the sandbox) and webhook ingestion, the reminder and no-reply handoff scheduler, background outbox retries with backoff and a lease, a background priority in the rate limiter, the merged timeline, the read-only conversation view, migration 0003, and the live eval harness with a shared judge. Wrote 60 holdout conversations before running them (85% on the first run), then fixed the 4 causes. A live run of the Docker image on Postgres with the poller on found a bug SQLite had hidden: ingest flushed a conversation before its NDR (foreign key violation). Fixed, and SQLite now enforces foreign keys so the tests catch it. Also fixed: webhook registration is retried after a failed boot, and the harness no longer scores a network outage on its own machine as a wrong answer. Added optional rate-limit pacing after one run showed ~57 s waits. A review by a second model showed that run had used a lower local limit (20) and that pacing let poller requests slow customer reads: pacing is now per priority, measured live (table in ARCHITECTURE.md) and off by default. 43 new tests (209 in total). | Reviewed by me |
| 2026-12-22 | Claude Code | Reviewed the Day 1 code and fixed 12 bugs, each with a regression test: an opt-out blocked after an outcome, a crash when a conversation restarts, unescaped AWB paths, an asyncio lock tied to one event loop, connect timeouts treated as possibly committed, a pagination cap, AWB digits masked as phones, unmasked tracebacks, naive SQLite datetimes, a Decimal cost, no warning for default secrets, one HTTP client per request. Then built Day 2: rules NLU, templates, IST dates, state machine, outbox write-back, Claude fallback with structured output on masked text, eval endpoints, migration 0002 (checked on SQLite and Postgres 16) and 139 new tests, including the 300-sample replay. Ran 8 live conversations against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Day 1: wrote the discovery note, the FastAPI skeleton, the data model and migration, the TMS client (limiter, backoff, idempotency), the fake TMS with fault injection and its tests, the Dockerfile and Render blueprint, and CI. Ran the client against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Checked the plan against the problem PDF and fixed 8 gaps (metric wording, slot windows, openers, demo script). | Reviewed by me |
| 2026-12-21 | Claude Code | Read the brief, transcript and problem PDF. Profiled the pilot data. Probed the TMS sandbox (pagination cap, idempotency replay, validation errors). Drafted README, ARCHITECTURE and PLAN. | Reviewed and edited by me |
