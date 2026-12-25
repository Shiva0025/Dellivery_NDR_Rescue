# Dellivery NDR Rescue

An AI agent that reaches every cash-on-delivery customer whose delivery failed (an **NDR**, non-delivery report) within 30 minutes. It chats with them in their language (English, Hindi, Hinglish, Tamil), agrees on a fix and writes that one outcome back to Dellivery's TMS before the parcel is sent back to the brand (**RTO**, return to origin). The fix can be a new delivery slot, a corrected address, a switch to prepaid or a confirmed return. The NDR desk watches every conversation live and can take any of them over.

> Status: **Day 5 of 5: every core feature (M1–M6), both goals (G1, G2) and two of the three bonus items are built.** Day 5 added brand rules (G2: per brand, the tone, the outcomes the bot may offer and book, and its reply languages), fixes from live testing (an honest answer to "where do you deliver?", the right city for a new address, a console tab that notices a login from another tab), a local load test that found and fixed three problems under load (see [`docs/LOADTEST.md`](docs/LOADTEST.md)), the [live demo script](docs/DEMO.md), the [walkthrough notes](docs/WALKTHROUGH.md), 97 tricky test conversations (which found and fixed a consent bug: "not sure" at the confirmation used to book) and a list of [what production would need](ARCHITECTURE.md) (ARCHITECTURE §9). Day 4 brought the ops console and the customer web chat: a filterable queue with live updates, the conversation and timeline view, takeover and release, agent replies under the same no-promise filter, outcomes booked by hand through the same exactly-once outbox, metrics, and a demo seeding button. Day 3 made the service find NDRs on its own (poller plus webhook), send one reminder, hand silent customers to ops and retry parked TMS writes; a live harness runs the 300 pilot conversations against the real sandbox (results below). Day 2 was the conversation engine and the eval endpoints; Day 1 the TMS client, data model and deploy pipeline. The deploy runs on free tiers (Render web service, Neon Postgres) with the agent on rules only. See [`docs/PLAN.md`](docs/PLAN.md) for the 5-day plan, [`docs/discovery.md`](docs/discovery.md) for the discovery note and [`ARCHITECTURE.md`](ARCHITECTURE.md) for the design.

- **Live link:** https://dellivery-ndr-rescue-n3be.onrender.com — opens the ops console (test logins below); health: [`/healthz`](https://dellivery-ndr-rescue-n3be.onrender.com/healthz); the eval API is enabled. Free Render instance with Neon Postgres, rules only. On the deployed app, 20 pilot conversations scored 20/20 (median reply 0.32 s)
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
   - % delivered: confirmed by a later delivery event (shown as n/a: the sandbox has no delivery events)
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

More routes were added; the required ones are unchanged:

| Method & path | What it is for |
|---|---|
| `GET /api/eval/conversations/{id}` | Read-only view, also behind `EVAL_ENDPOINTS_ENABLED`: the full transcript (including a reminder sent while the customer was silent), the state, the LLM cost, and one timeline merging our events with the TMS `timeline[]`. `?timeline=false` skips the TMS call. |
| `POST /api/webhooks/tms/{token}` | TMS `ndr.created` webhook, registered at start-up when `TMS_API_KEY` and a public URL are set. The body only names an AWB; the NDR is always re-read from the TMS with our own key. |
| `GET /console` · `/api/console/*` | Ops console (login required): queue, conversation view, takeover/release, replies, manual outcomes, metrics, demo seeding, and `GET /api/console/stream` (server-sent events). |
| `GET/PUT /api/console/brands` · `POST /api/console/brands/reset` | Brand rules (G2): anyone logged in can read them, only the ops head can change them. |
| `GET /chat/{token}` · `/api/chat/{token}` | The customer's web chat. The token is the conversation id plus an HMAC, so links cannot be guessed; the console shows each conversation's link. |
| `GET /livez` | Liveness without a database call (Render's health check and the keep-warm ping); also answers `HEAD`. |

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
pytest -q                               # 570 tests, no network: fault injection, flows, jobs, console, brand rules, 300 + 60 replays, 106 tricky cases
python -m loadtest.run                  # local load test: Postgres in Docker + the fake TMS, no network (docs/LOADTEST.md)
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
| A free web service sleeps after 15 min without inbound traffic: background jobs (poller, reminders) stop and the next request waits about 50 s for a boot (measured). Overnight on 22–23 Dec a wake-up failed outright: Render answered `502` at each check from about 23:00 to 09:00 IST (cause not yet known) | The app pings its own public `/livez` every 5 minutes, so it does not go to sleep. GitHub's scheduler proved unreliable as the only keep-warm (a 10-minute schedule ran twice in 11 hours), so it is now an hourly backup. Render's 750 free hours a month cover one service around the clock (744 h in a 31-day month), so the console and web chat are served by this same service |
| Neon's free plan has 100 compute-hours a month; a database that never sleeps would use about 186 at the smallest size, then be suspended until the next month (`SQLSTATE 53000`) | The app is quiet when idle: pings and health checks never touch the database, the scheduler only looks when something can be due (plus one look an hour), and the poller remembers the NDRs it has handled |
| No budget for an LLM | Rules only (`LLM_ENABLED=false`) |

### Test logins

Open the live link (it goes to `/console`) and log in:

| Role | Email | Password | Can |
|---|---|---|---|
| NDR desk agent | `agent@ndr.demo` | `agent-demo-2026` | see the queue and metrics, take over and release, reply, book an outcome by hand |
| Ops head | `lead@ndr.demo` | `lead-demo-2026` | everything an agent can, plus **Seed demo NDRs** (fresh sandbox NDRs, contacted on the spot) and changing the **Brand rules** |

These are published demo accounts (`CONSOLE_USERS` in `.env.example`); a real deployment sets its own. To play the customer, open a conversation and click **Open customer chat**.

---

## Feature status

| ID | Requirement | Status |
|---|---|---|
| M1 | Discovery note (`docs/discovery.md`) | ✅ done: 2 pages on A4 or US Letter |
| M2 | Reliable TMS integration (pagination, 30 rpm, backoff, idempotency) | ✅ client, outbox and reconcile, tested against the fake TMS and the real sandbox. The poller reads every page at start-up and every 30 min, and otherwise only the last pages (about 3 requests a minute), at a lower priority than customer traffic. Load-tested locally with the sandbox's faults (500s, 429s, lost acknowledgements): exactly one write per shipment and no request over the limit ([`docs/LOADTEST.md`](docs/LOADTEST.md)). |
| M3 | Multilingual agent (en / hi / hinglish / ta), confirm, one reminder, polite close | ✅ an opener for each reason code, the customer's language and script, a new slot, a corrected address with a pincode check (valid and served), a landmark or a switch to prepaid, confirm before every write, corrections, IST dates (no Sundays, 3 days ahead, a concrete time window), a polite close on refusal (after the return is booked) and on abuse (nothing written). On the web chat and the eval API. One reminder after `REMINDER_AFTER_MINUTES` of silence, then a handoff to ops; nothing is ever written on silence. |
| M4 | Write-back plus a chronological timeline for each shipment | ✅ re-attempt, address, prepaid and RTO write-back through an outbox with one outcome per NDR, a fixed idempotency key, and a check of the shipment before any retry (tested with lost acknowledgements). A write still pending after the reply is retried in the background with the same key and the customer is told the result. One merged, chronological timeline per shipment (ours plus the TMS `timeline[]`), shown in the console's conversation view. |
| M5 | Ops console: list, filters, conversation view, takeover, metrics | ✅ `/console` (plain HTML + JS served by FastAPI): one row per NDR with queue chips (needs agent, no reply, write pending, resolved…), filters, live updates over server-sent events; transcript, shipment (phone masked), outbox rows with their idempotency keys and the merged timeline; takeover/release (only the controller changes, so a parked write still lands); agent replies blocked after STOP and checked by the no-promise filter; outcomes booked by hand through the same outbox (a second booking is refused); metrics counted per NDR. A WhatsApp-style customer chat at `/chat/{token}`. |
| M6 | PII masking, no false promises, STOP opt-out | ✅ logs masked (tracebacks included), only masked text goes to Claude and never address text, replies come only from templates with a banned-promise filter, STOP is honoured in every state |
| G1 | Eval harness on the 300 sample conversations, plus INR per rescue | ✅ `eval/run_eval.py` against the real sandbox, through the production Docker image on Postgres: **300/300** (rules only: LLM off, 0 calls, so ₹0 per saved shipment; 183 shipments saved). Holdout of 60 conversations written later: 60/60 live now, but **51/60 (85%) on the first, blind run**: the fixes were made against it, so 85% is the honest figure for unseen phrasing. Reports in [`docs/eval/`](docs/eval/). Tricky set (Day 5, `eval/tricky_conversations.jsonl`): 59 hard cases aimed at the hidden evaluation (addresses without commas, STOP look-alikes, "yes but morning", weekday names, outcome switches, language switches, abuse with a real request), judged also on **nothing written before the customer's yes**. First run **41/59 (69%)**. No miss wrote before the customer's yes, but 5 saved extra words in the address line (one also with the wrong city) and 2 missed an opt-out ("pls stop" and a Tamil one). Then 21 fresh cases written after those fixes: **19/21 (90%) on their one blind run**. A review after that found a consent bug from Day 2, live until this fix: at "Is that correct?", "not sure", "ok wait" or "I'll confirm later" booked the re-attempt, because they contain a yes-word. Now only a clear yes books. 16 review cases cover it and three smaller fixes; they are not blind. One more came from live use on 25 Dec ("can you list out what are address available for delivery?" was read as "deliver again"). Later on 25 Dec, after the user's next live chat ("can you give my address" went unanswered), a probe of 66 everyday messages at four points of the conversation (1,300 chats, all five reasons) found a **second consent hole, also live until this fix**: at the confirmation, a yes-word inside a question or about something else booked. Examples: "is my phone number correct?", or "the address is correct" at a date or return confirmation. Now neither is a yes. Seven cases cover it, the address questions, a Hindi complaint that was offered a return, and a landmark on its own. The pushed code failed 4 of the 7. The same probe in Hinglish, Hindi and Tamil (1,280 more chats) found the same hole in Hinglish ("address confirm karna hai" booked, because of "confirm"), about 12 unanswered questions, and short Hinglish messages answered in English; two more cases cover it. All 106 pass now. A review then found that the probes had tested almost no real yeses. Some had been refused: "சரியா இருக்கு", "हाँ, क्यों नहीं", "yes, confirm the address". Some meanings had flipped: "address sahi nahi hai" was read as "address is right", and "nobody came, cancel the order" lost the cancel. Both are fixed: 139 real yeses in four languages each book exactly once at every confirmation type, and 16 meaning checks pass. Finally, **40 new everyday messages (10 per language), written after all that, scored 30/40 (75%) on their one run** (en 8, Hinglish 9, Hindi 7, Tamil 6), with no early write. The 10 misses got "didn't understand" or went to a person, and are fixed now. **75% is the honest figure for wording the rules have not seen.** Still not understood: "hmm", "?", "bye", and a landmark sent while a date, payment or return is being confirmed. They get "didn't understand" with a one-time list of what the bot can do, then the open question again. The courier's phone number and a pickup from the hub go to a person. The live check of that build found one more bug: in a Hindi chat, an address typed in English letters ("Flat 12, 3rd Cross, MG Road, 560038") made the bot ask "Is that correct?" in English. An address, pincode, landmark or "ok" now keeps the chat in Hindi, Tamil or Hinglish; only everyday English words outside the address switch it. The new Hindi and Tamil sentences (who we are, time windows, apology, that list) are machine-written and need a native speaker's read. |
| G2 | Brand settings: tone, allowed actions, languages | ✅ **Brand rules** in the console (ops head edits, agents read). Tone: friendly or formal greetings and confirmations. Outcomes: address change, prepaid and RTO can be switched off; the bot then never offers them in any language and hands a request for one to ops, writing nothing. Languages: replies fall back to the closest allowed language, while STOP is understood in all four. Defaults reproduce every reply of the 300 + 60 replays byte for byte; eval API conversations always use the defaults. |
| Bonus | Pincode coverage check · replies in Tamil and Hindi script · (stretch) voice call after no reply | 🟡 coverage check (`serviceable`) and Tamil and Hindi script are done. Around the coverage check: "where do you deliver?" gets an honest answer in all four languages (the TMS checks one pincode at a time and has no list, so the bot offers to check any full address), and a new address in another city is written with that city. Voice is a stretch goal. |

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
  api/console.py   Ops console API: queue, view, takeover, replies, manual outcomes, metrics, seeding (Day 4)
  api/chat.py   Customer web chat API (signed links)                                      (Day 4)
  auth.py       Console logins: scrypt hashes, signed session cookie, two roles           (Day 4)
  events.py     In-memory change feed (published after each commit) and the SSE stream    (Day 4)
  static/       Console and web chat pages: plain HTML + JS, no build step                (Day 4)
  agent/brand.py  Brand rules (G2): tone, allowed outcomes, reply languages               (Day 5)
loadtest/       Local load test: the fake TMS as a flaky server, Postgres in Docker      (Day 5)
eval/           Live harness (run_eval.py), the shared judge, 60 holdout conversations (Day 3), 106 tricky ones and 40 everyday messages (Day 5)
scripts/        tms_smoke.py: a read-only check against the real sandbox
tests/          Unit and integration tests, including a fake TMS with fault injection
docs/           discovery.md, PLAN.md, DEMO.md (live demo script), WALKTHROUGH.md, LOADTEST.md, eval/ reports
data/           Synthetic pilot pack supplied by the organisers (ndr_events.jsonl, sample_conversations.jsonl).
                The names and phone numbers in it are fake, but the code still treats them as PII
                and never logs them raw.
```

---

## AI usage log

| Date | Tool | What it was used for | Human check |
|---|---|---|---|
| 2026-12-25 | Claude Code | The user's next live chat: "Hi, can you give my address" got "didn't understand", "yes, but I want to confirm address" was taken as a yes. Added an answer for the address on file (then "right? a day; wrong? the new address"). A probe of 66 everyday messages × 4 conversation points × 5 reasons (1,300 chats) then found a consent hole (a yes-word inside a question, or about something else, booked at the confirmation), a Hindi complaint offered a return, and about 15 unanswered questions. Fixed: question and yes-about-something-else are never a yes; answers for who is writing, time windows, phone number, someone else receiving, no cash; apology for complaints; landmark on its own; first unclear reply lists what the bot can do. Then the same probe in Hinglish, Hindi and Tamil (1,280 chats): the same consent hole in Hinglish ("address confirm karna hai"), about 12 unanswered questions, and short Hinglish messages answered in English (detection now trusts one clearly Hinglish word in a short message). An advisor review found refused real yeses and flipped meanings (fixed; 139 yeses and 16 meaning checks now pass), address-issue chats still listing dates for complaints, and questions after a booking sent to ops. 40 new messages scored 30/40 on their one run, then fixed. The live check then caught a Hindi chat switching to English on an address in English letters (fixed). 172 new tests, 9 tricky cases. | 3,807 probe chats at six conversation points: only a real yes writes. The 360 earlier conversations give the same outcomes; one reply changed (HOLD027, an address in a Hinglish chat, now answered in Hinglish). The pushed code failed 4 of the first 7 new tricky cases. 570 tests pass |
| 2026-12-25 | Claude Code | Fixed a bug the user found on the live site: in an address-issue chat, "can you list out what are address available for delivery?" was read as "deliver it again" (it says "delivery"), and the bot offered days for the old address. The 23 Dec coverage fix knew only fixed wordings; a coverage question is now also any question with a place word (address, area, pincode, इलाका, பகுதி) and an availability word (available, serviceable, delivery), unless it names a day, slot or address or says "same address". 15 new tests, including the user's conversation, and one tricky case. | The user's conversation now gets the coverage answer and the address question again; the same 360 earlier conversations give the same replies as the pushed code; 388 tests pass |
| 2026-12-25 | Claude Code | Requirements audit against the brief found the discovery note at almost 4 printed pages (the brief allows 2). Cut it from 1,520 to about 800 words, keeping every part M1 names (users, today's process, risks, scope in and out, RTO rate and re-attempt success); the data-mix table became one line and two legal risks one row. Also corrected "token bucket" (the limiter is a sliding window). | Rendered to PDF at 11 pt with 2 cm margins: 2 pages on A4 and on US Letter |
| 2026-12-24 | Claude Code | Wrote ARCHITECTURE §9, what production would need, in three groups: before the first real customer (WhatsApp templates, an always-on host, alerting, separate secrets, single sign-on, data retention, phone-scope opt-out), before a second instance (state now in memory, the connection held during TMS waits, the TMS limit per key) and to prove it works (the LLM fallback, delivery records, native-speaker review). Each "today" claim was checked in the code first. | Review pending |
| 2026-12-24 | Claude Code | Checked every endpoint on the live site once: 75 checks over all 27 API endpoints and the pages, both success and error cases (wrong key 401, unknown ids 404, agent refused seeding and brand edits, a refund promise blocked in an agent reply, a Sunday refused, a second hand booking refused, wrong webhook path 404). Writes went to a throwaway sandbox tenant; brand rules were left on their defaults. | All passed; the one first-run failure was the check's own request body (an empty outcome list, correctly refused), and the corrected request returned 404 as expected |
| 2026-12-24 | Claude Code | Tricky-conversation tests: 59 hard cases with gold fixed before the first run (41/59), judge extended with handoff gold, the new address's city and a no-write-before-consent check; fixed the misses as patterns (addresses without commas or with request words around them, more opt-out and yes forms, relative times, typos, romanised Tamil, "already received" or a damaged item goes to a person); then 21 fresh cases written after the fixes (19/21 blind) and their two misses fixed. Advisor review then found that "not sure" or "ok wait" at the confirmation booked (a Day 2 bug, live): fixed so that hesitation or change words cancel a yes-word there; also "the parcel came while I was out, send it tomorrow" no longer goes to a person, "2nd time" is not a date, and "14 Brigade Road" answers "which street?" without a pincode; 16 review cases added. | Probes showed the consent bug on the pushed code and gone after the fix. The 360 earlier conversations replay with the same replies before and after; all 456 replayed on a Saturday, a Sunday and two late evenings with no errors, no double write and no invalid booking; 6 of the fixes confirmed against the real sandbox through a local app with throwaway tenants |
| 2026-12-24 | Claude Code | Pre-push review of all Day 5 work: read the full diff, ran the 365 tests on Python 3.12 (the Docker image's version; the local venv is 3.14), built the deploy image and started it on a throwaway Postgres 16 (migrations 0001–0003, console, brand rules saved, read back and reset through the API, agent refused with 403), secret scan. After the push, short live checks on the deployed app: the coverage answer, a brand rule switched off and reset, the two-tab check served. They found a regression from the city fix: "14 Brigade Road, Bengaluru 560038" was no longer read as an address (the city left one street part, and a street needs two). | Fixed with 7 tests; replaying all 360 conversations gives the same replies and written addresses as before the fix |
| 2026-12-23 | Codex (OpenAI) | The user had Codex review the local project files (not GitHub) as a hackathon evaluator. Scorecard: problem understanding, technical depth and backend reliability excellent; business relevance very good; conversational intelligence good; production readiness needs improvement; submission readiness incomplete (the repo was not yet public or pushed). | It changed no files (checked against file times). Follow-ups planned: a production-readiness section in ARCHITECTURE and harder test conversations |
| 2026-12-23 | Claude Code | Local load test (`loadtest/`, `docs/LOADTEST.md`): the fake TMS served over HTTP with the sandbox's faults and 30/min limit, Postgres 16 in Docker, no Neon, Render or sandbox. The first run found three problems: a race creating the tenant row when conversations start at once with a new key (500s), database connections held while waiting for a TMS slot (pool ran out with 30 customers on one key), and the limiter reusing a slot exactly 60 s later (4 requests over the TMS limit). All fixed. Also the live demo script (`docs/DEMO.md`), the walkthrough notes (`docs/WALKTHROUGH.md`), M3 and M4 marked done after checking each requirement against code and tests. | Review pending. After the fixes: 300/300, 300/300 and 30/30 shipments with exactly one write, 0 double bookings, 0 server errors, 0 requests over the limit. 3 new tests (tenant race, limiter margin, TMS-only opt-out after the read moved); the pool fix is shown by the rerun, not a unit test |
| 2026-12-23 | Claude Code | Fixes from the user's live testing: (1) after an unserviceable pincode, "where do you deliver?" was read as "deliver it again" and the bot asked for a day; it now says it can't list areas but checks any full address, and asks for a whole new address; (2) a new address was always written with the NDR's city ("..., Delhi, near the park, Mumbai - 110033"); the city now comes from the customer's message or the pincode; (3) the console showed "ops head" while another tab had logged in as the agent, so seeding failed with "ops head only"; the tab now notices and re-renders. Checked the sandbox: 560100 really is unserviceable, 560038 and 110033 are served, there is no endpoint that lists areas, and it accepts the corrected city. | Review pending. 27 new tests. The city fix changed 14 replies in 7 of the 60 held-out replays, all from a wrong city to the right one (for example Gachibowli 500032: Bengaluru → Hyderabad); the 300 sample replays are unchanged. Four address conversations re-run on the real sandbox; two-tab case checked in headless Chrome |
| 2026-12-23 | Claude Code | Day 5 part 1 (committed 24 Dec): brand rules (G2) in the engine, API and console, 14 whole-sentence template variants in 4 languages, 40 tests (checked by deliberately breaking the rules: 15 and 3 failures, and 2 for the release fix below), a byte-for-byte replay diff against the previous commit, a headless-Chrome run of the new panel and a check against the real sandbox. An advisor review set the design (eval conversations ignore the rules, the "yes" re-check, parked writes still land) and then found a bug: after a brand-rule handoff, release could repeat an empty proposal; fixed so the bot asks for the outcome again. | Review pending; the Hindi and Tamil wording of the new variants (and of `info.coverage`) still needs a native speaker's read. 334 tests at the time; replies identical with the defaults (380 conversations) |
| 2026-12-23 | Claude Code | Day 4: the ops console and customer web chat (auth, live change feed, queue, takeover, agent replies, manual outcomes through the outbox, metrics, demo seeding) with 62 tests, a stricter no-promise filter for agent text (4 languages), and smoke runs of the production image on Postgres against the real sandbox. Two advisor reviews shaped it: state untouched on takeover, no SQL from idle tabs, the TMS timeline fetched only on open; then fixes for a release that could book an outdated proposal, a refused manual action that changed what the bot said was booked, a write-pending chat that could be stranded or later mis-described, and live updates wiping a half-typed reply. | Review pending. 280 tests; smoke run 28/29 on the real sandbox (the miss was the script's own race with the poller's first sweep: queue and metrics agreed at 31 once it settled); typed input checked in headless Chrome |
| 2026-12-23 | Claude Code | Diagnosed the overnight outage: GitHub ran the 10-minute keep-warm twice in 11 hours, Render put the service to sleep and later answered 502 at each check. Measured a normal cold wake (48 s), added a self-ping to the app's own `/livez`, and made the GitHub workflow an hourly backup. | Review pending. Checked live: no outside traffic for 22 minutes after the deploy, then `/livez` answered in 0.39 s (a cold wake takes about 48 s) |
| 2026-12-22 | Claude Code | Moved the deploy to free tiers after the budget went to zero: Render's free web service kept warm by a ping, Neon's free Postgres (Render's expires in 30 days), rules only. Set up the Neon CLI and project, ran the migrations on Postgres 18, and measured that an idle pooled connection does not keep Neon awake. Made the background jobs send no SQL when idle so the database can sleep within the free quota, with tests that count SQL statements. | Reviewed by me |
| 2026-12-22 | Claude Code | Day 3: built the poller (feed order probed on the sandbox) and webhook ingestion, the reminder and no-reply handoff scheduler, background outbox retries with backoff and a lease, a background priority in the rate limiter, the merged timeline, the read-only conversation view, migration 0003, and the live eval harness with a shared judge. Wrote 60 holdout conversations before running them (85% on the first run), then fixed the 4 causes. A live run of the Docker image on Postgres with the poller on found a bug SQLite had hidden: ingest flushed a conversation before its NDR (foreign key violation). Fixed, and SQLite now enforces foreign keys so the tests catch it. Also fixed: webhook registration is retried after a failed boot, and the harness no longer scores a network outage on its own machine as a wrong answer. Added optional rate-limit pacing after one run showed ~57 s waits. A review by a second model showed that run had used a lower local limit (20) and that pacing let poller requests slow customer reads: pacing is now per priority, measured live (table in ARCHITECTURE.md) and off by default. 43 new tests (209 in total). | Reviewed by me |
| 2026-12-22 | Claude Code | Reviewed the Day 1 code and fixed 12 bugs, each with a regression test: an opt-out blocked after an outcome, a crash when a conversation restarts, unescaped AWB paths, an asyncio lock tied to one event loop, connect timeouts treated as possibly committed, a pagination cap, AWB digits masked as phones, unmasked tracebacks, naive SQLite datetimes, a Decimal cost, no warning for default secrets, one HTTP client per request. Then built Day 2: rules NLU, templates, IST dates, state machine, outbox write-back, Claude fallback with structured output on masked text, eval endpoints, migration 0002 (checked on SQLite and Postgres 16) and 139 new tests, including the 300-sample replay. Ran 8 live conversations against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Day 1: wrote the discovery note, the FastAPI skeleton, the data model and migration, the TMS client (limiter, backoff, idempotency), the fake TMS with fault injection and its tests, the Dockerfile and Render blueprint, and CI. Ran the client against the real sandbox. | Reviewed by me |
| 2026-12-21 | Claude Code | Checked the plan against the problem PDF and fixed 8 gaps (metric wording, slot windows, openers, demo script). | Reviewed by me |
| 2026-12-21 | Claude Code | Read the brief, transcript and problem PDF. Profiled the pilot data. Probed the TMS sandbox (pagination cap, idempotency replay, validation errors). Drafted README, ARCHITECTURE and PLAN. | Reviewed and edited by me |
