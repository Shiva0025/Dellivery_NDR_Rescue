# Dellivery NDR Rescue

**A multilingual chat agent that rescues failed cash-on-delivery orders: it reaches the customer, agrees one
fix, and writes that fix to the courier's TMS exactly once.**

When a courier cannot deliver a cash-on-delivery parcel, the TMS raises an **NDR** (non-delivery report). If
nobody acts, the parcel goes back to the brand (**RTO**, return to origin) at INR 150–200 each. This service
picks up every NDR, opens a chat with the customer in English, Hinglish, Hindi or Tamil, agrees a new
delivery slot, a corrected address, a switch to prepaid or a confirmed return, and books it in the TMS. An
ops console shows every conversation live and lets the NDR desk take any of them over.

| | |
|---|---|
| **Live app** | https://dellivery-ndr-rescue-n3be.onrender.com (opens the ops console) |
| **Logins** | `lead@ndr.demo` / `lead-demo-2026` (ops head) · `agent@ndr.demo` / `agent-demo-2026` (agent) |
| **Eval API** | `POST /api/eval/conversations`, `POST /api/eval/conversations/{id}/messages` (enabled on the live app) |
| **Built** | All core requirements (M1–M6), both goals (G1, G2), 2 of the 3 bonus items. Rules-first, LLM off |
| **Evidence** | 300/300 pilot conversations on the real sandbox (22 Dec) · 979 tests · blind first runs reported below |

---

## Try it in 3 minutes

1. Open the live app and log in as the ops head (`lead@ndr.demo` / `lead-demo-2026`).
2. Click **Seed demo NDRs**. It creates fresh NDRs in the TMS sandbox and messages each customer at once.
3. Open a freshly seeded **Not reachable** row, then **Open customer chat ↗**. Type `tomorrow evening`, then
   `yes`. (On a Saturday the bot says there are no Sunday deliveries and proposes Monday evening; `yes`
   books that.)
4. Back in the console, the conversation view shows the outbox row with its idempotency key
   `ndr:<ndr_id>:reattempt:v1`, and the timeline shows `OUTCOME_CONFIRMED` and `TMS_WRITE_DONE` next to the
   TMS's own events.
5. Try a Hindi or Tamil row (`कल शाम को भेज दो`, `நாளை மாலை`), an address change, or `STOP`.

The live app sends one reminder after 2 minutes of silence and moves the row to the ops queue 2 minutes
later; a late reply is still answered. Seeding needs the organisers' TMS sandbox to be up. If it is not,
open any **Resolved** row to see a finished conversation, its outbox row and its timeline. The full
15-minute script is [`docs/DEMO.md`](docs/DEMO.md).

---

## The problem

| Today (manual NDR desk) | Pilot target (4 weeks) |
|---|---|
| A 40-person desk calls customers from a spreadsheet | Every NDR customer contacted on chat within **30 min** |
| About 35% of customers reached, often after the courier has already marked RTO | Re-attempt success **> 70%**, counted only when a later TMS delivery event confirms it |
| RTO rate **31%** on pilot brands, at INR 150–200 per RTO | RTO rate **< 24%** |
| No time-to-resolve tracking | Median time to resolve **< 2 h** |
| n/a | LLM cost **< INR 10 per rescued shipment** |

The TMS it must work with is flaky by design: 30 requests a minute per key, 500s, 429s, lost
acknowledgements, and a webhook that drops events. Users, today's process, risks and scope:
[`docs/discovery.md`](docs/discovery.md).

## How it works

```mermaid
flowchart LR
  TMS["Dellivery TMS<br/>(sandbox, 30 req/min)"]
  ING["Ingest<br/>poller + webhook"]
  ENG["Conversation engine<br/>rules NLU · state machine ·<br/>templates in 4 languages"]
  OUT["Outbox<br/>one outcome per NDR,<br/>fixed idempotency key"]
  DB[(Postgres)]
  CHAT["Customer web chat"]
  EVAL["Eval API"]
  CON["Ops console<br/>queue · takeover · metrics"]

  TMS -- "NDR feed" --> ING --> ENG
  CHAT <--> ENG
  EVAL <--> ENG
  ENG -- "after the customer's yes" --> OUT -- "write + reconcile" --> TMS
  ENG <--> DB
  OUT <--> DB
  CON <--> DB
```

1. **Ingest.** The poller reads every page of the NDR feed within the rate limit; the webhook only speeds it
   up, because it drops events. Each new NDR gets an opener that states why delivery failed, in the
   customer's language and script.
2. **Converse.** A rules-first parser and a state machine collect one concrete outcome: a re-attempt (today
   to 3 days ahead in IST, no Sundays, a named time window), a corrected address (the pincode is checked
   with the TMS for validity and courier coverage), a switch to prepaid, or a return. Every outcome is
   repeated back, and **only a clear yes to that confirmation books it**.
3. **Write back exactly once.** The outcome goes through an outbox with a fixed idempotency key. Before any
   retry the shipment is re-read, so a lost acknowledgement never becomes a second booking. Couriers are
   penalised for double bookings.
4. **Guard rails.** STOP is final (TMS opt-out, one confirmation, then silence). Silence gets one reminder,
   then a handoff to the ops queue, and nothing is ever written on silence. Replies come only from
   templates, so the bot cannot promise refunds, discounts or free delivery. Phone numbers and addresses are
   masked before any log line or AI prompt.
5. **Ops console.** A live, filterable queue, the transcript and a merged timeline per shipment, takeover and
   release, agent replies under the same no-promise filter, outcomes booked by hand through the same outbox,
   brand rules, and metrics (contacted, % within 30 min, saved, median time to resolve, INR per save).

Design, data model and trade-offs: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## What is technically interesting

- **Exactly-once against a TMS that loses acknowledgements.** A fixed idempotency key per outcome, a unique
  outbox row per NDR, and a reconcile read before every retry. Load-tested locally with the sandbox's faults:
  one write per shipment, 0 double bookings, 0 requests over the limit ([`docs/LOADTEST.md`](docs/LOADTEST.md)).
- **Consent is tested, not assumed.** Besides the scored sets, 11,116 probe chats send everyday messages at
  every point of a conversation. None of them books an outcome without a yes at its own confirmation; the
  only other writes are STOP opt-outs. Testing found and closed several consent holes, such as "yes?" and
  "kal ki delivery cancel kar do" booking.
- **Four languages, including Hinglish and Tamil script**, with language detection that keeps a Hindi chat
  in Hindi when the customer types an address in English letters.
- **Zero LLM cost by design.** The rules handle all 300 pilot conversations. A Claude fallback on masked text
  exists but is switched off (no budget), so nothing a customer types goes to any AI.
- **Built for free tiers.** Render's free web service is kept awake by a self-ping that never touches the
  database, and the background jobs send no SQL while idle, so Neon's free Postgres can sleep.

## Results

The organisers' 300 pilot conversations were developed against. Every other set was written before it was
first run, so its first run is the honest score for unseen wording; the fixes that followed were made
against it, so "now" is not blind.

| Set | First (blind) run | Now |
|---|---|---|
| 300 pilot conversations (organisers' gold), rules only | developed against (not blind) | 300/300 on the real sandbox (22 Dec); all 300 pass in `pytest` on the current code |
| 60 holdout conversations | 51/60 (85%) | 60/60 in `pytest` on the current code |
| 59 tricky cases, then 21 more | 41/59 (69%), then 19/21 (90%) | all pass |
| 200 everyday conversations: set A (140), then held-back set B (60) | 92/140 (66%), then 51/60 (85%) | all pass |
| 85 mid-chat conversations | 66/85 (78%), 0 safety failures | 84/85 |

On the deployed app (22 Dec), 20 of the pilot conversations scored 20/20 with a median reply of 0.32 s.

Full record, scoring rules and known misses: [`docs/TESTING.md`](docs/TESTING.md).

## Feature status

| ID | Requirement | Status |
|---|---|---|
| M1 | Discovery note | ✅ [`docs/discovery.md`](docs/discovery.md), 2 pages |
| M2 | Reliable TMS integration: pagination, 30 rpm, backoff, idempotency | ✅ client, limiter with priorities, outbox and reconcile; tested under injected faults and load |
| M3 | Multilingual agent: opener per reason, outcome, confirm, one reminder, polite close | ✅ en / Hinglish / hi / ta, on the web chat and the eval API |
| M4 | Write-back and a chronological timeline per shipment | ✅ re-attempt, address, prepaid and RTO; merged timeline (ours plus the TMS `timeline[]`) |
| M5 | Ops console: list, filters, conversation view, takeover, metrics | ✅ `/console`, live updates over server-sent events |
| M6 | PII masking, no false promises, STOP opt-out | ✅ masked logs and prompts, template-only replies with a promise filter, STOP in every state |
| G1 | Eval harness on the 300 samples, INR per rescue | ✅ `eval/run_eval.py`: 300/300 on the real sandbox (22 Dec), ₹0 per saved shipment (LLM off); the same 300 run in `pytest` |
| G2 | Brand settings: tone, allowed actions, languages | ✅ **Brand rules** in the console; eval API conversations always use the defaults |
| Bonus | Pincode coverage check | ✅ `GET /v1/pincodes/{pin}`: unserviceable pincodes are refused in chat |
| Bonus | Replies in Tamil and Hindi script | ✅ every template in both scripts |
| Bonus | Voice call after no reply | ❌ not built |

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python 3.12, FastAPI, uvicorn, httpx |
| Data | SQLAlchemy 2.1 (async), Alembic migrations, Postgres (Neon, psycopg 3) in production, SQLite (aiosqlite) locally |
| Agent | Rules-first NLU and templates (`app/agent/`); optional Claude fallback via the `anthropic` SDK, off |
| Security | Fernet encryption of stored TMS keys and phone numbers (`cryptography`), scrypt password hashes, HMAC-signed chat links |
| Frontend | Plain HTML, CSS and JavaScript served by FastAPI (no build step) |
| Quality | pytest + pytest-asyncio, ruff, gitleaks, GitHub Actions CI |
| Hosting | Render free web service (Docker), Neon free Postgres |

## API

The two required evaluation endpoints keep their exact names. They are enabled when
`EVAL_ENDPOINTS_ENABLED=true`, as on the live app.

| Method & path | Input | Reply |
|---|---|---|
| `POST /api/eval/conversations` | `{"awb", "tms_api_key"}` | `{"conversation_id", "messages": [{"text"}]}` |
| `POST /api/eval/conversations/{id}/messages` | `{"text"}` | `{"messages": [{"text"}]}`, returned only after any TMS write-back has finished |

An unknown AWB or conversation returns `404`, a wrong `tms_api_key` returns `401`, and a TMS that stays down
while the conversation starts returns `503`. Once the customer has confirmed, a TMS outage is not an error:
the reply says the booking is being confirmed and the same outbox row is retried, so the TMS still ends up
with exactly one write. An opted-out customer gets an empty `messages` list.

```bash
BASE=https://dellivery-ndr-rescue-n3be.onrender.com
curl -s -X POST $BASE/api/eval/conversations -H 'Content-Type: application/json' \
  -d '{"awb": "<awb>", "tms_api_key": "<sandbox tenant key>"}'
curl -s -X POST $BASE/api/eval/conversations/<conversation_id>/messages -H 'Content-Type: application/json' \
  -d '{"text": "kal shaam ko bhej do"}'
```

Other routes:

| Method & path | Purpose |
|---|---|
| `GET /api/eval/conversations/{id}` | Read-only view: transcript, state, LLM cost and the merged timeline (`?timeline=false` skips the TMS call) |
| `POST /api/webhooks/tms/{token}` | TMS `ndr.created` webhook; the NDR is always re-read from the TMS with our own key |
| `GET /console` · `/api/console/*` | Ops console and its API (login required), including `GET /api/console/stream` (server-sent events) |
| `GET/PUT /api/console/brands` · `POST /api/console/brands/reset` | Brand rules: everyone logged in can read them, only the ops head can change them |
| `GET /chat/{token}` · `/api/chat/{token}` | The customer's web chat; the token is the conversation id plus an HMAC, so links cannot be guessed |
| `GET /livez` · `GET /healthz` | Liveness without a database call · health including the database |

## Setup

**Prerequisites:** Python 3.12 or newer and git. Docker is needed only for the image and the load test.

```bash
git clone https://github.com/Shiva0025/Dellivery_NDR_Rescue.git && cd Dellivery_NDR_Rescue
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env              # SQLite by default: no database to set up
alembic upgrade head
uvicorn app.main:app --reload     # http://localhost:8000 (console at /console)
```

Tests and checks:

```bash
pytest -q                         # 979 tests, no network or keys needed (a fake TMS injects faults)
ruff check .
pre-commit install                # optional: gitleaks and ruff on every commit
python -m loadtest.run            # optional: local load test with Postgres in Docker (docs/LOADTEST.md)
```

The production image runs migrations and then uvicorn. It expects `DATABASE_URL`; for a quick local run,
point it at a writable SQLite path or any Postgres URL:

```bash
docker build -t ndr-rescue .
docker run --rm -p 8000:8000 -e DATABASE_URL=sqlite+aiosqlite:////tmp/ndr.db ndr-rescue
```

To talk to the real sandbox, create a tenant and put its `api_key` into `.env` as `TMS_API_KEY`. Then the
poller picks up its NDRs, and the read-only smoke test walks the whole feed:

```bash
curl -s -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants \
  -H 'Content-Type: application/json' -d '{"name":"local-dev"}'
python -m scripts.tms_smoke
```

### Configuration

Every setting is listed with its default in [`.env.example`](.env.example). The main ones:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | SQLite locally; Neon's **direct** (non-pooler) connection string in production |
| `TMS_API_KEY` | Sandbox tenant key; enables the poller and demo seeding |
| `EVAL_ENDPOINTS_ENABLED` | Turns on the two evaluation endpoints |
| `SESSION_SECRET`, `PII_HASH_SALT` | Required secrets in production (Render generates them); the app warns if they are left at the default |
| `CONSOLE_USERS` | Console logins as `email:password:role`; the default is the two published demo logins |
| `LLM_ENABLED`, `ANTHROPIC_API_KEY` | Optional Claude fallback on masked text; without a key the agent runs on rules only |
| `REMINDER_AFTER_MINUTES`, `HANDOFF_AFTER_REMINDER_MINUTES` | Silence handling (120 and 120; the live demo uses 2 and 2) |
| `OPT_OUT_SCOPE` | `phone` (default) or `shipment` (the demo, because every sandbox NDR has the same phone number) |

Never commit `.env`: it is in `.gitignore`, and gitleaks runs in pre-commit and in CI.

### Deploy (free: Render + Neon)

1. **Database.** Create a free [Neon](https://neon.com) project in Singapore (`aws-ap-southeast-1`) and copy
   the **direct** connection string (host without `-pooler`): migrations need a direct connection.
2. **Web service.** In Render, **New → Blueprint** and pick this repo. [`render.yaml`](render.yaml) creates a
   free Docker web service and asks for `DATABASE_URL` and `TMS_API_KEY`; it generates `SESSION_SECRET` and
   `PII_HASH_SALT`.
3. **Keep it awake.** The app GETs its own `/livez` every 5 minutes (`KEEP_WARM_MINUTES=5`), so the free
   service does not sleep. [`keep-warm.yml`](.github/workflows/keep-warm.yml) is an hourly backup when the
   repository variable `LIVE_URL` is set.
4. Every push to `main` redeploys: the container runs `alembic upgrade head`, then uvicorn.

| Free-tier limit | What the app does about it |
|---|---|
| Render's free web service sleeps after 15 idle minutes (a cold start took about 48 s) | Self-ping every 5 minutes; Render's 750 free hours cover one service all month |
| Render's free Postgres expires after 30 days | The database is on Neon's free plan, which does not expire |
| Neon's free plan has 100 compute-hours a month | Pings and health checks never touch the database, and idle jobs send no SQL (about 2.2 of the 100 compute-hours used from 22 to 26 Dec) |
| No LLM budget | Rules only (`LLM_ENABLED=false`) |

### Test logins

| Role | Email | Password | Can |
|---|---|---|---|
| NDR desk agent | `agent@ndr.demo` | `agent-demo-2026` | see the queue and metrics, take over and release, reply, book an outcome by hand |
| Ops head | `lead@ndr.demo` | `lead-demo-2026` | everything an agent can, plus **Seed demo NDRs** and changing the **Brand rules** |

These demo accounts are published on purpose (`CONSOLE_USERS`); a real deployment sets its own. To play the
customer, open a conversation and click **Open customer chat ↗**.

## Repository layout

```
app/
  main.py            FastAPI app, health endpoints, background jobs on start-up
  config.py          Settings from the environment (.env.example lists them all)
  tms/client.py      TMS client: sliding-window limiter with priorities, retry/backoff, pagination, idempotent writes
  agent/             Conversation engine
    nlu.py             rules NLU (intents, dates, slots, addresses, languages)
    engine.py          state machine: what to ask next, confirmations, outcomes
    templates.py       every reply in 4 languages, plus the no-promise filter
    writeback.py       exactly-once outbox
    brand.py           brand rules (G2) · dates.py IST rules · llm.py optional Claude fallback
    conversations.py   start a conversation, post a message · timeline.py merged timeline
  api/               eval.py (required endpoints), console.py, chat.py, webhooks.py
  ingest.py, jobs.py NDR poller and webhook ingestion; reminder, handoff, outbox retries
  auth.py, security.py  console logins and sessions; encryption, signed links, keyed hashes
  models.py, db.py   data model (ARCHITECTURE §6) and the async engine; migrations in alembic/
  static/            console and web chat pages (HTML, CSS, JS)
tests/               979 tests and a fake TMS with fault injection (map in docs/TESTING.md)
eval/                live harness (run_eval.py), the judge, and the test sets written for it
loadtest/            local load test: the fake TMS as a flaky HTTP server, Postgres in Docker
scripts/tms_smoke.py read-only check against the real sandbox
data/                pilot pack supplied by the organisers (synthetic names and phone numbers, treated as PII)
docs/                discovery note, plan, demo script, walkthrough notes, testing record, load test, AI usage log
```

## Known limitations

- **Rules-first understanding.** Unseen wording is where the agent misses: blind first runs scored 66% to
  90% across the sets above. When it does not understand, it asks again or hands over; in the 11,116
  probe chats it never booked without a yes. Known misses:
  [`docs/TESTING.md`](docs/TESTING.md#known-misses-and-gaps).
- **Hindi and Tamil sentences are machine-written** and need a native speaker's review before launch.
- **"Delivered" cannot be measured yet.** A booked outcome counts as saved; success needs the TMS's later
  delivery events, which the sandbox does not have (the console shows n/a).
- **The LLM fallback is built but off**, so its accuracy and cost on real traffic are not measured.
- **Single free instance.** Locks, the rate limiter and the live feed are in memory, and the app depends on
  the organisers' sandbox: when the sandbox is down, new conversations and seeding fail with a clear error.
- **"% within 30 min" was 72.8% on the live app on 26 Dec**, because one batch of NDRs was already waiting
  when the current sandbox key was set; every other NDR was contacted within 30 minutes
  ([`docs/DEMO.md`](docs/DEMO.md)).
- The voice-call bonus is not built.

## Future improvements

From [ARCHITECTURE §9](ARCHITECTURE.md#9-what-production-would-need), in order:

1. WhatsApp Business templates instead of a web-chat link, on an always-on instance with alerting.
2. Separate, rotated secrets; single sign-on for the desk; a data retention period; opt-out by phone.
3. Shared state (Postgres row locks, a shared rate limiter) before a second instance.
4. The masked Claude fallback for turns the rules miss, measured against the rules on real traffic.
5. Success measured from the TMS's delivery records, and a native-speaker review of every template.

## AI usage log

Claude Code was the coding assistant throughout. The full log, with what each session did and how the
result was checked, is in [`docs/AI_USAGE.md`](docs/AI_USAGE.md); rows marked "Review pending" there have
not yet been read line by line by a person.

| Date | Tool | What it was used for | How it was checked |
|---|---|---|---|
| 21 Dec | Claude Code | Read the brief and the problem PDF, probed the sandbox, drafted the plan; Day 1: discovery note, TMS client, data model, CI, deploy | Plan checked against the PDF (8 gaps fixed); reviewed by me |
| 22 Dec | Claude Code | Reviewed Day 1 (12 bugs fixed), built the conversation engine and eval endpoints (Day 2), ingestion, jobs and the live harness (Day 3); moved the deploy to free tiers | 300-sample replay; holdout 51/60 blind; reviewed by me |
| 23 Dec | Claude Code, Codex | Ops console and web chat (Day 4), brand rules (Day 5), fixes from live testing, load test; Codex reviewed the local files once and changed nothing | Live checks on the real sandbox; load test reruns |
| 24 Dec | Claude Code | Tricky conversations, an endpoint check of the live site, production-readiness section | Tricky set 41/59 blind; consent bug found and fixed |
| 25 Dec | Claude Code | Everyday questions, the 200 and 85 conversation sets, probes, consent fixes | Blind runs, 11,116 probe chats, 360 replays unchanged |
| 26 Dec | Claude Code | Review of the pushed build (5 faults fixed), repository clean-up and this README | Full suite, replays, secret scan of the tree and history |

## Project

Built solo by the repository owner for India AI Open Round 2 (Dellivery NDR Rescue brief), with Claude Code
as the coding assistant (see the AI usage log). Planning notes: [`docs/PLAN.md`](docs/PLAN.md). Walkthrough
notes: [`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md). There is no licence file in this repository.
