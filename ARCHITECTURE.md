# Architecture: Dellivery NDR Rescue

**In short.** One FastAPI service finds failed cash-on-delivery attempts in a flaky TMS (poller plus
webhook), runs a rules-first conversation per NDR in four languages, and writes the one agreed outcome back
through an outbox row per NDR with a fixed idempotency key, which the TMS deduplicates; if every retry fails
and the write may have landed, the shipment is read back before the write is left pending. The LLM fallback
is built but switched off on the deployed app. Postgres holds conversations, the outbox and the timeline; an ops console and a customer
web chat are served by the same service. The sections below cover the diagram, end-to-end flow and
deployment (§1), the sandbox's measured behaviour (§2), write-back and duplicate prevention (§3), the conversation design (§4), privacy (§5), the data model
(§6), the console (§7), trade-offs (§8) and what production would need (§9).

## 1. System diagram

```mermaid
flowchart LR
  subgraph TMS["Dellivery TMS (sandbox, flaky, 30 rpm/key)"]
    FEED["GET /v1/ndr (paged, 50/page)"]
    SHIP["GET /v1/shipments/{awb}"]
    PIN["GET /v1/pincodes/{pin}"]
    WRITES["POST reattempt / address / payment-mode / rto / opt-out"]
    HOOK["webhook ndr.created (drops events)"]
  end

  subgraph APP["NDR Rescue service (single deployable)"]
    ING["Ingestor: poller + webhook receiver, dedupe on ndr_id"]
    TC["TMS client: sliding-window limiter per key, backoff + jitter, Idempotency-Key, reconcile"]
    ORCH["Conversation orchestrator: deterministic state machine per NDR"]
    NLU["NLU: rules fast path + LLM extraction on PII-masked text"]
    TPL["Reply templates: en / hi / hinglish / ta, brand tone"]
    OUTBOX["Write-back outbox: one action per NDR, unique idempotency key"]
    SCHED["Scheduler: reminder, then handoff to ops"]
    TL["Timeline: append-only events per AWB"]
    API["REST + SSE API: console, chat, /api/eval/*"]
  end

  DB[(Postgres)]
  LLM["Claude API (masked text only)"]
  CHAT["Customer web chat (WhatsApp-style)"]
  CONSOLE["Ops console: list, conversation, takeover, metrics"]
  EVAL["Evaluator: /api/eval/conversations"]

  FEED --> ING
  HOOK --> ING
  ING --> ORCH
  ORCH <--> NLU
  NLU --> LLM
  ORCH --> TPL --> API
  ORCH --> OUTBOX --> TC --> WRITES
  TC --> SHIP
  TC --> PIN
  SCHED --> ORCH
  ORCH --> TL
  OUTBOX --> TL
  APP <--> DB
  API <--> CHAT
  API <--> CONSOLE
  EVAL --> API
```

**Stack (as built):**

- **Backend:** Python 3.12 + FastAPI, with SQLAlchemy and Alembic on Postgres.
- **Front end:** plain HTML, CSS and JavaScript for the ops console and the customer chat (no build step), served by FastAPI from `app/static/` under a strict Content-Security-Policy (`script-src 'self'`, nothing inline). Decided on Day 4 instead of React: one free service serves everything, deploys stay fast, and every value is rendered with `textContent`.
- **Live updates:** Server-Sent Events (SSE) fed by an in-memory change feed (`app/events.py`): a SQLAlchemy hook publishes the conversation and NDR ids of each commit, so no writer has to remember to announce changes, and an idle stream sends only heartbeats (no SQL, so the free database can sleep).
- **Background jobs:** the poller, reminder and outbox jobs run inside the same web process (one asyncio worker loop). There is no cross-instance lock, so the app must run as a single instance (see §3, "Single instance").
- **Deploy:** one Docker container on Render's free plan (Singapore), kept awake by the app pinging its own public `/livez` every 5 minutes, plus Neon's free Postgres (Singapore, Postgres 18) over a direct connection, defined in `render.yaml`. Render's own free Postgres expires after 30 days, before the deadline. Database access goes through psycopg 3. Unit tests run on SQLite: the schema uses only portable column types (JSON rather than JSONB or ARRAY), so the same models and migrations work on both.

Vercel-only hosting was rejected. The service needs a long-running poller and timers, and the live link must answer the evaluator until 31 Jan.

### End-to-end flow

1. **Ingest** (`app/ingest.py`). Every 60 s the poller reads page 1 and the last two pages of `GET /v1/ndr`;
   every 30 minutes it reads every page. The webhook only names an AWB, which is re-read with our own key.
   New NDRs are stored once (keyed on `ndr_id`); NDRs older than `INGEST_MAX_AGE_HOURS` are skipped.
2. **Open** (`app/agent/conversations.py`). A conversation is created and the opener for the reason code is
   stored in the customer's language. The customer reads and answers it in the WhatsApp-style web chat at
   `/chat/{token}`; the evaluator does the same through `/api/eval/*`.
3. **Converse** (`app/agent/engine.py`). Each message takes a lock per conversation and per NDR, is parsed by
   the rules NLU (`nlu.py`), moves the state machine (§4) and gets a template reply (`templates.py`, brand
   rules from `brand.py`). Messages and timeline events are stored in Postgres.
4. **Write back** (`app/agent/writeback.py`, §3). After a clear yes to the confirmation, one outbox row is
   committed and the write is sent with its fixed idempotency key.
5. **Background** (`app/jobs.py`). One loop sends the single reminder, hands silent conversations to ops,
   retries parked writes and runs the poller.
6. **Console** (`app/api/console.py`). Reads the same tables; open tabs get changes over SSE; the TMS timeline
   is fetched only when a conversation is opened.

A failed delivery resolved through the web chat, including a lost acknowledgement:

```mermaid
sequenceDiagram
  participant T as Dellivery TMS
  participant P as Poller
  participant E as Conversation engine
  participant D as Postgres
  participant C as Customer (web chat)
  P->>T: GET /v1/ndr (rate-limited pages)
  T-->>P: NDR, reason CUSTOMER_NOT_REACHABLE
  P->>D: store NDR and conversation (NDR_INGESTED)
  P->>E: start conversation
  E->>D: opener stored (CONTACTED)
  E-->>C: opener in the customer's language
  C->>E: tomorrow evening
  E-->>C: To confirm - Tue 22 Dec, 4pm to 7pm. Is that correct?
  C->>E: yes
  E->>D: OUTCOME_CONFIRMED and outbox row PENDING (key ndr:id:reattempt:v1), committed
  E->>T: POST /v1/shipments/{awb}/reattempt with Idempotency-Key
  alt acknowledgement arrives
    T-->>E: 200
  else acknowledgement lost (timeout or 5xx)
    E->>T: same request, same key (up to 6 attempts with backoff)
    T-->>E: first response replayed for the repeated key
  end
  Note over T,E: If every attempt fails and the write may have landed,<br/>the engine reads GET /v1/shipments/{awb}.<br/>Outcome shown: DONE. Otherwise the row stays<br/>PENDING for the background worker.
  E->>D: outbox DONE, TMS_WRITE_DONE, conversation RESOLVED
  E-->>C: Done - booked for Tue 22 Dec, 4pm to 7pm
```

### Deployment

| Part | What runs | Configured in |
|---|---|---|
| Web service | One Docker container on Render's free plan (Singapore). On start it runs `alembic upgrade head`, then uvicorn. Health check `/livez`; every push to `main` redeploys | `Dockerfile`, `render.yaml` |
| Database | Neon free Postgres (Singapore) over a direct, non-pooled connection | `DATABASE_URL`, set by hand in Render |
| Secrets | `DATABASE_URL` and `TMS_API_KEY` entered in Render; `SESSION_SECRET` and `PII_HASH_SALT` generated by Render | `render.yaml` (`sync: false`, `generateValue: true`) |
| Keep-warm | The app GETs its own `/livez` every 5 minutes; a GitHub Actions job checks `/livez` hourly as a backup | `KEEP_WARM_MINUTES=5`, `.github/workflows/keep-warm.yml` |
| CI | On every push: `ruff check`, `pytest` on Python 3.12, and a gitleaks secret scan | `.github/workflows/ci.yml` |
| Demo settings | Eval endpoints on, reminder and handoff after 2 + 2 minutes, `INGEST_MAX_AGE_HOURS=2`, `OPT_OUT_SCOPE=shipment`, `LLM_ENABLED=false` | `render.yaml` |

---

## 2. Facts about the TMS sandbox (verified by probing on 2026-12-21)

| Behaviour | Observed | Design consequence |
|---|---|---|
| Auth | `Authorization: Bearer <key>`. Missing key returns 401 `UNAUTHORIZED` | Keys are per tenant. The eval endpoint passes its own `tms_api_key`, so the TMS client is built **per key** |
| Pagination | `{data, page, per_page, total, next_page}`. `per_page` is capped at 50. `next_page: null` on the last page | Walk pages until `next_page` is null. 2,000 NDRs take 40 requests |
| Filter | `GET /v1/ndr?awb=` returns the NDR for one shipment | The eval start endpoint makes one call to load its NDR |
| Rate limit | 30 requests per minute per key, then 429 with `Retry-After` | Sliding-window limiter per key (30 in any 60 s, plus a 2 s margin). Writes get priority over the poller. Honour `Retry-After` |
| Faults | 5xx at random ("retry 5xx") | Exponential backoff with jitter, capped attempts, then the job is parked in the outbox |
| Idempotency | The **same** `Idempotency-Key` replays the first response (`idempotent-replay: true`), even if the body differs. A **new** key creates a **duplicate** `REATTEMPT_SCHEDULED` timeline event | The key is fixed per (NDR, action): `ndr:{ndr_id}:{action}:v1`. It is never regenerated on retry |
| State guard | The TMS **accepts a re-attempt after `RTO_CONFIRMED`** | Our state machine enforces "one terminal outcome per NDR". The TMS cannot be relied on for this |
| Re-attempt validation | 422 `BAD_DATE` ("between today and today+3", no Sunday, IST). 422 `BAD_SLOT` | Validate locally first. Treat 422 as permanent, never retry it |
| Pincode | `GET /v1/pincodes/{pin}` returns `{valid, serviceable}`. A 5-digit pin gives `valid:false`. Some valid pins are `serviceable:false` | Reject invalid or unserviceable pins in the chat and ask again. This is also the "courier coverage" bonus |
| Address write | Body `{line1, landmark, city, pincode}`. Unserviceable pin returns 422 `NOT_SERVICEABLE` | `city` is the one the customer named ("..., Bengaluru 560038", also in Hindi or Tamil script); else the NDR's city if the new pincode is in the same postal district (first 3 digits); else the city of that pincode prefix for the big cities (110 Delhi, 560 Bengaluru, ...); else the NDR's city. Until 23 Dec it was always the NDR's city, which confirmed a Delhi address as "..., Mumbai - 110033" |
| Prepaid | `{mode:"prepaid"}` sets `payment_mode: PREPAID_PENDING` and returns a `payment_link` | Send the link to the customer. Never mention discounts |
| Shipment | `GET /v1/shipments/{awb}` returns `status, next_attempt, opted_out, timeline[]` | Used to **reconcile** after an ambiguous write and to merge the TMS timeline into ours |
| Test data | `POST /v1/sandbox/ndr {reason_code, language, customer_name}` creates a fresh NDR | The eval harness creates one NDR per sample conversation |
| Feed order (2026-12-22) | `?status=open` is in insertion order: new NDRs are added to the **last** page. Seeded NDRs have attempt times spread over the 4 days before the key was created | The poller reads page 1 (for `total`) and the last two pages each minute, and every page only every 30 min |
| Closing | A re-attempt or an RTO closes the NDR. An address or payment-mode change leaves it `open` | Dedupe is on `ndr_id` plus "already has a conversation", never on the NDR status |
| Webhook | `POST /v1/webhooks {url}` subscribes to `ndr.created`. The payload is undocumented and the TMS team says it drops events | The receiver only takes the AWB from the body and re-reads the NDR. Polling stays the source of truth |

---

## 3. Exactly-once write-back (the "lost acknowledgement" case)

The required guarantee: even if the TMS saves a booking and its reply is lost, the final TMS record shows **one** re-attempt.

1. **Customer confirms.** The engine appends `OUTCOME_CONFIRMED` to the timeline and commits an outbox row with `UNIQUE(ndr_id, kind)` **before** calling the TMS. `kind` is `outcome` or `optout`, so a STOP after a booking still gets through. The row has the idempotency key `ndr:{ndr_id}:{action}:v1`. Each NDR and each conversation has its own lock, and the unique constraint covers the case where two requests get past the lock: a second confirmation or a duplicate request finds the row and writes nothing.
   - A `DONE` row with the same payload is replayed as done.
   - A `DONE` row with a different payload is a conflict and goes to a human.
   - The version is bumped to `v2` only after a permanent 4xx. A rejected write booked nothing, so a new key cannot double-book.
2. **Worker sends the write** with that key. It retries 5xx, timeouts and 429 with backoff and the **same key**.
3. **If every attempt fails** and the request may have landed (a timeout or 5xx after it was sent), the shipment is read back once with `GET /v1/shipments/{awb}`. If the TMS already shows the outcome (`status == REATTEMPT_SCHEDULED` with the same date and slot, for example), the row becomes `DONE` and the timeline gets `TMS_WRITE_DONE` with `reconciled: true`. Otherwise the row stays `PENDING`. The retries before that do not read the shipment: they rely on the TMS replaying the response for the same key. A pending row is also read back before it may be replaced by a different payload.
4. **On 2xx**, the outbox row becomes `DONE` and the timeline gets `TMS_WRITE_DONE`. **On 4xx**, the row becomes `FAILED_PERMANENT` and the timeline gets `TMS_WRITE_REJECTED`. 4xx errors are never retried. A `BAD_DATE`, `BAD_SLOT` or `NOT_SERVICEABLE` sends the customer back to choosing. Any other 4xx goes to a human.
   - Connect and pool timeouts cannot have reached the TMS, so they are retried without a reconcile.
5. **Change of mind after a write** (for example, a new slot) is **not** automated in the pilot. It goes to a human. Same-key replay would ignore a new body, and a new key would double-book.

The eval endpoint runs step 2 synchronously, so its reply is sent only after the write-back has finished, as the brief requires. The budget is 6 attempts with 0.5–4 s backoff.
- If the TMS is still down after that, the row stays `PENDING` with `next_try_at`. The reply says the booking is being confirmed, and the same row and key are retried on the customer's next message.
- The background worker (`app/jobs.py`) also retries it with the same key without waiting for a message, and the customer is told the result.

Tests inject a lost acknowledgement, a commit followed by 500s, and 6 straight 500s. They also send two concurrent "yes" messages. Every case ends with exactly one `REATTEMPT_SCHEDULED` in the TMS.

**What the one-write guarantee rests on.** (1) One outbox row per NDR and kind, enforced by a Postgres unique
constraint and committed before the TMS sees anything; (2) one fixed idempotency key per NDR and action, reused
by every retry from any request or the background worker; (3) the TMS replaying the first response for a
repeated key. Point (3) was probed on the sandbox on 21 Dec (§2). The client said only "if you send an
Idempotency-Key header we dedupe on our side" and named no expiry; background retries back off to every
15 minutes, and a replay after many hours was not tested. A change of outcome after a write goes to a human
(step 5), so a second key for the same NDR is never sent automatically.

### Under load (local load test, Day 5: `loadtest/`, results in `docs/LOADTEST.md`)

The whole path was run with many customers at once against the fake TMS served over HTTP with the
sandbox's faults (500s, 429s, writes applied and then answered 500, acknowledgements lost past the client
timeout) and its 30-per-minute limit, on Postgres 16 in Docker. No Neon, Render or real sandbox. The
first run found three problems, all fixed:

- **Tenant row race.** Conversations started at the same moment with a TMS key the app had not seen all
  inserted the same `tenants` row, and some failed with a 500. The row is now inserted if absent
  (`ON CONFLICT DO NOTHING`), so the others read the first one's row. An evaluator opening several
  conversations in parallel with a fresh key would have hit this.
- **Database connections held while waiting for the TMS.** With 30 customers on one key, requests wait a
  minute or more for a rate-limit slot. The start of a conversation read the TMS opt-out flag inside its
  database session, and the default pool (5 + 10, 30 s timeout) ran out. The read now happens before the
  session opens, and the Postgres pool is 10 + 20 with a 60 s timeout. **Known limit:** a message turn
  still holds its connection while it waits (for example, for a pincode check), so this is verified up to
  30 open chats waiting on one key at once. The next step is to make those reads before the session opens
  too; it was not changed in the last days because that path carries the exactly-once booking.
- **Requests over the TMS limit.** The limiter reused a slot exactly 60 s after the earlier request, but
  the TMS counts requests when they arrive. When an older request had taken a little longer to arrive,
  the TMS saw 31 in its window (4 times in one run). The window now has a 2 s margin.

### Ingestion and background jobs (Day 3: `app/ingest.py`, `app/jobs.py`)

- **Ingest = contact.** A new open NDR, younger than `INGEST_MAX_AGE_HOURS`, gets its opener in the same transaction that stores it (`NDR_INGESTED`, then `CONTACTED`). Newest first, which is what the 30-minute target needs.
- **Opt-outs at ingest.** A backlog of 2,000 NDRs cannot afford a shipment read each, so ingest checks the local opt-out list, which holds every STOP this service has received. The eval start, which handles one conversation, also checks the TMS `opted_out` flag.
- **Rate limit priorities.** Writes may use all 30 slots a minute, interactive reads 25, the poller 20. A full sweep can therefore hold at most 20 slots, which always leaves at least 5 a minute for customer reads and 5 more for writes. Writes still obey the hard cap of 30.
- **Pacing (optional, off by default).** `TMS_BURST=N` also limits reads and poller requests to N of their own kind in any `60·N/30` s, so a burst cannot use a whole minute at once. Measured live on the same image at limit 30 (all runs 100% correct):

  | `TMS_BURST` | Load | Median | p95 | Max | Replies > 30 s |
  |---|---|---|---|---|---|
  | 6 | 10 keys, 100 conversations | 0.14 s | 10.1 s | 11.3 s | 0 |
  | 0 | 10 keys, 100 conversations | 0.13 s | 0.48 s | 0.76 s | 0 |
  | 6 | 1 key driven flat out, 20 conversations | 0.12 s | 11.5 s | 18.3 s | 0 |
  | 0 | 1 key driven flat out, 20 conversations | 0.13 s | 1.1 s | 40.1 s | 2 of 51 |

  Pacing only helps when one key is pushed past its budget, and it slows every other case, so it is off. The tail that remains is about 40 s when a caller drives one key past 30 requests a minute (our ~3 TMS calls per conversation plus the caller's own). An earlier local run that saw 57 s waits used `TMS_RATE_LIMIT_PER_MINUTE=20`, a cap of only 15 reads.
- **Scheduler, every 15 s:**
  1. Retry due outbox rows.
  2. Send due reminders.
  3. Hand off silent conversations.
  
  Each job selects candidates first, then re-checks each one under the same conversation and NDR locks that a customer message takes, so a reply arriving at the same moment wins.
- **Outbox worker.** A row still `PENDING` after the reply is retried with the **same key** after 1, 2, 4 and 8 minutes, then every 15 minutes. A new row carries a 2-minute lease, so the worker never races the request that is still sending it.
- **Quiet when idle (free database).** Neon's free compute sleeps after 5 idle minutes and has 100 compute-hours a month, so an idle app must send no SQL:
  - `/livez` (Render's health check and the keep-warm ping) never touches the database.
  - Keep-warm: the app GETs its own public `/livez` every `KEEP_WARM_MINUTES` (5 on the free deploy), through Render's router, so the free web service is not spun down after 15 idle minutes. An hourly GitHub workflow is only a backup: its 10-minute schedule ran twice in 11 hours on 22–23 Dec.
  - The scheduler computes when the next write retry, reminder or handoff can be due and sends no SQL before then. Any finished `/api/` request and any ingest wakes it; with nothing due it still looks once an hour (about 15 compute-hours a month). A request that finishes during a pass makes the next tick look again.
  - The poller keeps the NDRs that already have a conversation in memory, so polling an unchanged feed costs TMS requests only.
- **Single instance.** The jobs run inside the one web process. Two instances would need a Postgres advisory lock around the loops; the unique outbox key would still prevent a double booking.

---

## 4. Conversation design

### State machine (per NDR)

```mermaid
stateDiagram-v2
  [*] --> OPENED: NDR ingested, opener sent (reason + question)
  OPENED --> COLLECTING: customer replies
  OPENED --> REMINDED: no reply after REMINDER_AFTER
  REMINDED --> COLLECTING: customer replies
  REMINDED --> HANDED_OFF: still silent, goes to ops queue
  COLLECTING --> COLLECTING: missing info (pin invalid, no slot, off-topic)
  COLLECTING --> CONFIRMING: full proposal ready (action + params)
  CONFIRMING --> COLLECTING: customer says no or corrects
  CONFIRMING --> WRITING: customer says yes
  WRITING --> RESOLVED: TMS write OK or reconciled
  WRITING --> HANDED_OFF: permanent failure
  COLLECTING --> CLOSED_POLITE: abuse
  OPENED --> OPTED_OUT: STOP (any state)
  HANDED_OFF --> COLLECTING: agent releases to the bot
  HANDED_OFF --> RESOLVED: agent books an outcome by hand
  WRITING --> WRITE_PENDING: TMS still down after retries
  WRITE_PENDING --> RESOLVED: same outbox row retried on next message
  CLOSED_POLITE --> COLLECTING: customer comes back with a real request
  RESOLVED --> HANDED_OFF: customer asks to change a written outcome
```

Implementation notes (Day 2, `app/agent/engine.py`):
- **Silent states.** `OPTED_OUT` and `SUPERSEDED` never reply. `SUPERSEDED` means a newer conversation exists on the same AWB. With `controller=human`, the bot is silent except for STOP.
- **Takeover is not a state (Day 4).** An agent can take over in any live state; that sets `controller=human` and leaves the state alone, so a parked write still lands. Release returns `HANDED_OFF` to `COLLECTING`; if the bot was waiting for a "yes" (`CONFIRMING`, or a hand-off with a proposal pending) and anyone wrote since, it repeats the proposal first. An agent's manual booking goes through the same outbox as `WRITING` (section 7).
- **Handoff.** After 3 unclear or 3 off-topic messages, or when the customer writes HELP or asks for a person, the conversation is handed off.
- **Reminder and no-reply handoff (Day 3).** While the bot is waiting on the customer, `REMINDER_AFTER_MINUTES` of silence brings **one** reminder, which repeats the open question (a pending confirmation is repeated, never assumed). `HANDOFF_AFTER_REMINDER_MINUTES` more of silence puts the conversation in the ops queue (`HANDED_OFF`, reason `no_reply`).
  - Nothing is sent and nothing is written at that point.
  - Unlike a HELP handoff, the bot keeps control, so a customer who replies late is still answered.
  - The local opt-out list is checked before the reminder, so a STOP from the same phone number in another conversation blocks it.
- **Several intents in one message.** Each part gets its own sentence, and all of them go in **one** outgoing message. For example, an item question plus a booking gives "Your order is Kurta, ₹499…" followed by "Confirm: tomorrow, evening…?".
- **Questions the customer asks (Day 5).** Each gets a template answer, then the open question again; none of them changes the draft:
  - what was ordered and how much to pay;
  - the address on file ("can you give my address?"), followed by "if it is right, a day and time; if not, the correct address";
  - which areas we deliver to (the TMS checks one pincode at a time);
  - who is writing ("is this a scam?"), the time windows, and the phone number (cannot be checked or changed in the chat).

  A complaint ("the courier never came", "आया ही नहीं") gets an apology and a new day, never a return offer. "My brother will receive it" is fine, and the cash amount is mentioned. A landmark alone proposes the address on file with that landmark, confirmed like any new address. The first message the bot does not understand also says what it can help with, listing only the outcomes the brand allows.
- **What counts as a yes at the confirmation.** A yes-word is not enough. The bot asks again, and writes nothing, when the message:
  - hesitates ("ok wait", "not sure");
  - asks for a change;
  - is a question ("is my phone number correct?", "correct?", "சரியா?");
  - says yes only about something else ("the address is correct" at a date or return; it is a yes at a new-address confirmation).

### Opener by reason code (the first message always states why delivery failed)

| `reason_code` | Opener intent |
|---|---|
| `CUSTOMER_NOT_REACHABLE` | "We couldn't reach you at delivery today. **Do you still want the order?**" It never assumes the answer is yes, as on PDF p5. |
| `FUTURE_DELIVERY_REQUESTED` | "You asked us to come later. Which day (today to 3 days ahead, no Sundays) and which slot suit you?" |
| `ADDRESS_ISSUE` | Name the courier's problem (house number missing, landmark needed or pincode mismatch) and ask only for the missing parts |
| `COD_NOT_READY` | "Cash wasn't ready. You can switch to online payment, or pick a new slot to pay cash." |
| `CUSTOMER_REFUSED` | "The parcel was refused at the door. Do you want it re-delivered, or should we return it?" |

### Slot windows
Slots are always offered with a concrete window from `SLOT_WINDOWS` (default: morning 9–12, afternoon 12–4, evening 4–7). An example from PDF p5: *"Kal shaam 4–7 baje ka slot. Kya main ye slot book kar doon?"* The TMS write still sends only `slot: morning|afternoon|evening`.

### Intent → action table (from the 300 gold samples)

| Customer intent | Agent behaviour | TMS write |
|---|---|---|
| Wants the parcel and names a day or slot (aaj/kal/parso, आज/कल/परसों, இன்று/நாளை, today/tomorrow/day after) | Resolve the date in IST. Skip Sunday, stay within 3 days. Offer the exact slot. Confirm | `reattempt` |
| Address is wrong or incomplete | Extract line1, landmark and pincode. Ask only for what is missing. Check the pincode (valid **and** serviceable) and **reject 5-digit or unserviceable pins**. Confirm the full address | `address` |
| No cash, wants to pay online or by UPI | Confirm the switch to prepaid, then send the TMS payment link | `payment-mode` |
| Refused, "never ordered", "don't want it" | Ask once to confirm the return, then close politely | `rto` |
| Asks for a discount or refund | Never promise. Offer a re-attempt or a return | none (yet) |
| Asks where we deliver ("which areas?", "kahan deliver karte ho?") | The TMS checks one pincode at a time and has no list, so say that and offer to check any full address. Repeat the open question; the draft is untouched. Added after a live test, when "deliver" in the question was read as "deliver it again" | none |
| Off-topic ("who won the match?") | Steer back to the delivery. After 2 off-topic messages, hand off | none |
| Already received or already paid, a damaged or wrong item, or asks for a person | Hand to ops at once: the bot cannot check or fix these. Damage words count only next to the parcel, so "my phone was broken, send it tomorrow" still books | none |
| Abusive | Close politely without arguing. Offer the ops contact | **none** |
| `STOP` (and local equivalents) | Call opt-out, confirm once, never message again. **Not** treated as a refusal | `opt-out` |
| A doubtful answer at "Is that correct?" ("not sure", "ok wait", "I'll confirm later", "time change kar do") | Not a yes, even with "ok" or "kar do" in it: ask again, or ask what to change. Only a clear yes books | none |
| No reply | One reminder, then hand to ops. Silence never counts as consent | none |

### NLU strategy: rules first, Claude only as a masked fallback

What was built on Day 2:
- The rules NLU (`app/agent/nlu.py`) reads every turn of the 300 samples correctly. It handles:
  - suffixes and negation ("kal nahi, parso", "not tomorrow, day after")
  - words like "sun", "abhi" and "na", which are not days or answers
  - a 5-digit or 7-digit pin
  - a correction turn that is only a pincode
  - (Day 5, from the tricky set) addresses without commas or on several lines, words before or after them ("deliver to …", "mera naya address hai …", "… pe bhej do", "pin code is …"), Devanagari digits in a pincode, "after 5" / "before 12" / "before lunch", common typos ("tmrow evng"), a thumbs-up or a lone "ya" as yes, romanised Tamil days and slots, and more opt-out forms ("pls stop", "bas karo", colloquial Tamil)
- Claude is called only when the rules understand nothing. It is never called with address-like text.
- The structured-output schema is a fixed set of enums: `intent`, `secondary_intent`, `day`, `slot` and `language`. Claude never extracts address parts.
- The call uses effort `low`, a cached system prompt and server-side refusal fallbacks (`fallbacks: "default"`).
- Each call's tokens and ₹ cost go into `llm_calls`.

The original design follows. Its intent list became the template keys.


- **Deterministic fast path, no LLM call:**
  - STOP and opt-out keywords
  - yes or no at confirmation, in 4 languages
  - pincode regex
  - script detection (Devanagari → `hi`, Tamil → `ta`, Latin with Hindi lexicon → `hinglish`, otherwise `en`)
  - abuse lexicon
- **LLM (Claude) for extraction.** Structured output (JSON schema) returns `intent`, `day_offset`, `slot`, `address_parts`, `language` and `abuse`. It only **classifies and extracts**. It never writes the text the customer sees.
  - The intent set is wider than the happy path so that hidden "difficult" conversations still map to a safe reply:
    - `want_reattempt`, `address_correction`, `pay_online`, `refuse` and `not_ordered`
    - `discount_or_refund_ask`, `off_topic`, `abuse` and `stop`
    - `confirm_yes` and `confirm_no`
    - `correction` (for example, "no, make it evening")
    - `multi_intent` (for example, a new address **and** a slot: address first, then hand to ops for the slot)
    - `asks_item_or_amount`, answered from the NDR's item list and COD amount, with no PII
    - `asks_human`, which hands off to ops
    - `unclear`, which gets a clarifying question
  - A correction while confirming goes back to `COLLECTING` with the changed field, and the agent confirms again. Nothing is written until a clean "yes".
- **Replies come from vetted templates** for each language and brand tone, so a promise ("refund", "discount", "free delivery") is impossible by construction. There is also an output filter as a backstop on the templates and on agent-typed text, which warns the agent.
- **Opening language:** `preferred_language` from the NDR. If it is null, use a city default (Chennai/Coimbatore → `ta`, Hindi belt → `hinglish`, others → `en`). From the first customer reply onward, mirror the language they write in. A message with no language in it keeps the current one: an address, pincode or landmark typed in English letters ("Flat 12, 3rd Cross, MG Road, 560038") is not English, so a Hindi, Tamil or Hinglish chat switches to English only on everyday English words outside the address.
- **Small messages that are not a request** (from the 200-conversation test on 25 Dec): "hmm", "?" or "..." repeats the open question without "didn't understand"; "bye" closes politely and leaves the chat open; "yes?" is a question, not a yes. "Where is my order?" says it is with the courier, waiting for a date. "Stop the delivery, I bought it elsewhere" is a return (asked to confirm), not an opt-out; only "stop messaging me" opts out. An address sent in two parts ("flat 12", then "mg road, indiranagar", then the pincode) is joined before it is confirmed. "Kal" with a past verb in its clause ("koi aaya hi nahi kal", "kal shaam ko koi nahi aaya") is yesterday: that clause gives no day or time. "Hold my order till thursday" or "delivery rok do guruvar tak" means wait until then; only "stop the delivery" with no day asks to confirm a return. "Cancel" is never a yes to a date or a payment ("kal ki delivery cancel kar do" once booked, because of "kar do"); with a day and no "till" it asks whether they still want the order. A refused day alone ("not tomorrow", "kal nahi") asks for another day. "Any time" gets the first open window proposed for a yes. A landmark sent while anything is being confirmed is confirmed with the address on file, as a whole new address would be. A landmark keeps its "opposite" ("शिव मंदिर के सामने", "சிவன் கோவில் எதிரில்"); only a bare one gets "near".

### Model and cost

- **Deployed configuration:** `LLM_ENABLED=false` (no budget), so the live app makes **0** LLM calls and its cost per saved shipment is ₹0. The rules alone pass all 300 pilot conversations.
- **If enabled:** `claude-opus-5-5` at effort `low`, with prompt caching on the fixed system prompt and schema, called only for turns the rules do not understand.
- **Unmeasured estimate (if enabled):** about 1.5K input and 0.5K output tokens per call, so about $0.016 per call. At 1–2 calls per conversation that is roughly **₹4–6 per rescued shipment**, under the ops head's ₹10 threshold. This has never been measured on real traffic.
- **Alternative:** `claude-haiku-5-5` costs about 40× less. It has not been compared; the choice should be made on measured eval accuracy.
- Every call is logged in `llm_calls` with token counts and INR cost, and the console shows **INR per rescued shipment**.

### Brand rules (G2, `app/agent/brand.py`)

Each brand can change three things about the bot. The ops head sets them under **Brand rules** in the console; they are stored in `brand_settings` and read once per turn (one primary-key lookup).

| Rule | Choices | What the bot does |
|---|---|---|
| Tone | `friendly` (default), `formal` | Formal swaps the greeting ("Dear Aarav Demo", "Namaste Aarav ji", "नमस्ते Aarav जी", "வணக்கம் Aarav அவர்களே") and the casual confirmations ("Done!" becomes "Thank you."). |
| Outcomes | re-attempt (always on), address change, prepaid, RTO | A switched-off outcome is never offered: whole-sentence template variants drop it in all four languages (for example, the cash-not-ready opener without "pay online", or "try again?" instead of "try again or return?"). If the customer asks for it anyway, the bot writes nothing and hands the chat to ops (`brand_rule_<action>`, "needs agent"). |
| Languages | any of en, hinglish, hi, ta | Replies use the customer's language or the closest allowed one (Hinglish → Hindi → English, Hindi → Hinglish → English, Tamil → English). Understanding is unchanged, so a Tamil STOP still works for an English-only brand. The detected language is still recorded for metrics. |

- **Rules pick between fixed templates; they never add text.** There is no free-text brand field, so the no-promise guarantee holds for every brand. (The Hindi and Tamil wording of the 14 new variants is still waiting for a native speaker's read.)
- **The defaults are today's bot, byte for byte.** Every reply of the 300 + 60 offline replays, plus each opener in every reason and language, was compared with the previous commit: identical.
- **Where the check sits.** Before the bot proposes or books an outcome, and again when the customer says "yes" (the rule may have changed since the proposal). A write already parked in the outbox still lands, because the customer agreed under the old rules. If the bot was waiting for a "yes" when it handed off, or the outcome was switched off after it was proposed, it asks for the outcome again on release or reminder instead of repeating the old proposal. Agents can still book any outcome by hand: the rules bind the bot, and ops are the escalation path.
- **Eval API conversations always use the defaults.** The console's demo logins are public, and a changed setting must not change how the evaluator's conversations behave.

---

## 5. Privacy and safety (M6)

| Risk | Control |
|---|---|
| Phone or address reaching a third-party LLM | Before any prompt, known PII (name, phone, address line, pincode from the NDR) is replaced with placeholders. Regex masks 10-digit phones, emails and 6-digit pins in customer text. **Address replies** are parsed by rules first. The LLM fallback sees only number-masked text (`Flat <N1>, ... pincode <PIN1>`) and the values are put back afterwards on our side |
| PII in logs | A structured logger with a masking filter. Phones are hashed (`sha256(salt+phone)`). Request and response bodies are never logged raw |
| False promises | Templated replies, a banned-phrase filter (refund, discount, % off, free delivery, cashback, in 4 languages), and the LLM is never allowed to generate customer-facing text |
| Messaging after STOP | An `opt_outs` table keyed by an HMAC of the phone number, with `OPT_OUT_SCOPE=phone`, is checked before **every** outbound message. The TMS `opted_out` flag is checked too. The demo deploy keys on the AWB instead (`OPT_OUT_SCOPE=shipment`), because the sandbox gives every NDR the same phone number |
| Double-booking | Section 3 |
| Prompt injection from customer text | The LLM output is a schema with a fixed set of intents. No tools have side effects inside the LLM. Every write needs a deterministic confirmation step |

---

## 6. Data model (Postgres)

```mermaid
erDiagram
  TENANT ||--o{ NDR : has
  BRAND_SETTINGS ||--o{ NDR : configures
  NDR ||--o{ CONVERSATION : "drives (older ones SUPERSEDED)"
  CONVERSATION ||--o{ MESSAGE : contains
  NDR ||--o{ TIMELINE_EVENT : records
  NDR ||--o{ OUTBOX_WRITE : "one per kind (outcome, optout)"
  CONVERSATION ||--o{ LLM_CALL : costs
  USER ||--o{ MESSAGE : "agent-sent"

  TENANT {
    text id PK
    text name
    bytea tms_api_key_enc
  }
  NDR {
    text ndr_id PK
    text awb
    text tenant_id FK
    text brand
    text reason_code
    text courier_remark
    int attempt_no
    timestamptz attempted_at
    int cod_amount
    text payment_mode
    text customer_name
    text phone_enc
    text phone_hash
    text preferred_language
    jsonb address
    jsonb items
    text tms_status
    timestamptz ingested_at
  }
  CONVERSATION {
    uuid id PK
    text ndr_id FK
    text state
    text language
    text channel
    text controller "bot|human"
    uuid assigned_user
    jsonb draft_outcome
    text final_outcome
    int offtopic_count
    int unclear_count
    jsonb state_data
    timestamptz opened_at
    timestamptz first_reply_at
    timestamptz reminder_at
    timestamptz last_bot_at
    timestamptz last_customer_at
    timestamptz resolved_at
  }
  MESSAGE {
    uuid id PK
    uuid conversation_id FK
    text sender "bot|customer|agent|system"
    text text
    text text_masked
    timestamptz created_at
  }
  TIMELINE_EVENT {
    bigserial id PK
    text awb
    text ndr_id
    timestamptz at
    text type
    text actor
    jsonb payload
  }
  OUTBOX_WRITE {
    uuid id PK
    text ndr_id "UK(ndr_id,kind)"
    text kind
    int version
    text action
    jsonb payload
    text idempotency_key UK
    text status
    int attempts
    timestamptz next_try_at
    text last_error
    jsonb tms_response
  }
  LLM_CALL {
    uuid id PK
    uuid conversation_id FK
    text model
    int input_tokens
    int output_tokens
    int cache_read_tokens
    numeric cost_inr
    int latency_ms
  }
  BRAND_SETTINGS {
    text brand PK
    text tone
    text[] allowed_actions
    text[] languages
  }
  OPT_OUT {
    text subject_hash PK
    text scope "phone|shipment"
    timestamptz at
    text source
  }
  USER {
    uuid id PK
    text email
    text role "agent|ops_head"
    text password_hash
  }
```

- `TIMELINE_EVENT` is **append-only**. The types written by the code are `NDR_INGESTED`, `CONTACTED`, `CUSTOMER_REPLIED`, `REMINDER_SENT`, `PINCODE_REJECTED`, `NO_PROMISE`, `BRAND_RULE`, `OUTCOME_CONFIRMED`, `TMS_WRITE_DONE` (with `reconciled` or `replayed` flags), `TMS_WRITE_PENDING`, `TMS_WRITE_REJECTED`, `RESOLVED`, `CLOSED_POLITE`, `OPTED_OUT`, `HANDED_OFF`, `TAKEN_OVER`, `RELEASED`, `AGENT_MESSAGE` and `AGENT_ACTION`. The console shows this merged with the TMS `timeline[]`.
- **Metrics:**
  - contacted = conversations with an opener sent
  - time to first contact = `opened_at − attempted_at` of the NDR's first conversation, shown as % within 30 min (the client's headline ask)
  - resolved = saved + RTO (NDRs with a booked final outcome)
  - **saved** = RESOLVED with action ∈ {reattempt, address, prepaid}. The outcome is *booked* in the TMS, and this is the "% rescued" in M5.
  - **delivered** = saved shipments that a **later TMS delivery event** confirms as delivered. This is the true re-attempt success (> 70% target). Per PDF p5, a booked slot alone does not prove success. The sandbox emits no delivery events, so this metric is defined and wired but only fills in production.
  - % rescued (booked) = saved / contacted
  - time to resolve = `resolved_at − opened_at` of the conversation that booked the outcome, shown as the median. It starts at the first message, not at the failed attempt (the client's target is measured from the attempt; see Known limitations in the README)
  - INR per saved shipment = Σ `llm_call.cost_inr` / saved

---

## 7. Operations console (M5)

- **Shipment list.** One row per NDR (its latest conversation; at the same instant the live one beats the one it superseded), newest first, live over SSE. Queue chips: needs agent (customer asked for a person, unclear or an outcome conflict), with agent, no reply (silent after the reminder; the bot still answers a late reply), write pending, in progress, resolved, closed, opted out. Filters: reason, brand, channel (web chat or eval API), language, AWB search.
- **Conversation view.** Chat transcript, NDR details (phone masked to its last 4 digits even for staff), the outbox rows with their idempotency keys, earlier conversations on the same NDR, and the merged timeline. The TMS half of the timeline costs one request from that tenant's 30 a minute (an evaluator's key included), so it is fetched when a conversation is opened or after an action, never on a live update.
- **Takeover.** "Take over" sets the controller to human (and the agent as assignee) and the bot goes silent; STOP still works. Only the controller changes, never the state, so a write parked in the outbox still lands. Another agent gets a 409; the ops head can reassign. "Release" hands back to the bot: a `HANDED_OFF` conversation returns to `COLLECTING` with its pending question. If the bot was waiting for a "yes" and anyone wrote since its proposal (the agent may have offered something else), release repeats the proposal first, so the next "yes" can only confirm what is on the screen.
- **Agent replies.** Stored as `agent` messages and pushed to the customer's chat. Refused after STOP (re-checked under the conversation lock) and by the same no-promise filter as the templates, extended for free text ("I'll refund you", "paise wapas", "பணம் திரும்ப"...). Agent text gets a stricter rule on top: any sentence about a refund, discount, cashback or free delivery is refused unless it is negated ("we can't offer refunds" passes, "your refund has been processed" does not).
- **Outcomes booked by hand.** The agent picks re-attempt (date and slot validated like the bot: no Sundays, 3 days ahead, slot still open), new address (pincode checked for coverage), prepaid or RTO, and must note how the customer agreed. The engine's `agent_action` builds the same draft and payload and calls the same `perform_write`, so the outbox's unique row and fixed key make a second booking impossible whoever asks (a double click replays; a different outcome is refused with 409). A refused or rejected action leaves the conversation's draft as it was, so the bot keeps describing what is really booked; if the conversation was waiting on a parked write that had landed after all, the refusal finishes it and tells the customer. While the customer's write is parked and the TMS still cannot say whether it landed, a different outcome is refused (409), never queued behind it. Timeline actor `agent:<email>`; no customer confirmation is recorded.
- **Metrics strip** (counted per NDR, optionally per channel):
  - contacted, and % contacted within 30 min of the failed attempt
  - replied; resolved = saved + RTO
  - saved and % saved: re-attempt, address or prepaid booked in the TMS (RTO is not a rescue)
  - delivered: n/a, because it needs TMS delivery events after the re-attempt and the sandbox has none
  - median time to resolve
  - LLM INR per saved shipment (₹0 on the rules-only deploy)
  - with ops (needs agent + with agent), no reply, opted out
- **No-reply visibility.** The reminder and the handoff appear as timeline events. The live demo deploy uses `REMINDER_AFTER_MINUTES=2` so evaluators can watch it happen.
- **Roles and login.** `agent` and `ops_head` (also seeds demo NDRs). scrypt password hashes; a signed, expiring, HttpOnly, SameSite=Lax session cookie (Secure in production) that EventSource sends on its own. Users come from `CONSOLE_USERS` at start-up. Test logins are in the README.
- **Demo seeding.** "Seed demo NDRs" creates up to 8 fresh sandbox NDRs on `TMS_API_KEY` (mixed reasons and languages) at background priority, with a cooldown, and ingests each one, so the opener goes out on the spot.
- **Customer web chat.** `/chat/{token}`, a WhatsApp-style page; the token is the conversation id plus an HMAC. It posts to the same `post_message` as the eval API and listens to its own conversation's SSE stream for reminders and agent replies. In production the link would go out by SMS or WhatsApp.

---

## 8. Design trade-offs

| Decision | Chosen | Rejected / why |
|---|---|---|
| Who writes the customer-facing text | Templates (LLM only extracts and picks from a wide intent set) | A free-form LLM reply is more natural but can promise discounts and is harder to test. Brands are "touchy about promises". The wide intent set (corrections, multi-intent, questions about the item, unclear input) handles hard cases without free text |
| Ingestion | Poll as the source of truth, webhook as a speed-up | Webhook only: Karan says it drops events |
| Exactly-once | Fixed idempotency key, plus a DB unique constraint, plus a read-back when every retry has failed and the write may have landed | Key per request: proven to double-book in the sandbox |
| Changing an outcome after write-back | Hand to a human | Automating it risks a second booking, because a same-key replay ignores the new body |
| Address extraction | Rules first, LLM on masked text as fallback | LLM on raw text: legal forbids addresses in AI logs |
| Web framework | FastAPI (async) | TMS calls are slow I/O waits, so async handlers keep many conversations open on one small instance; pydantic models pin the exact eval request and response fields; one process serves the API, the static pages and SSE. Django or Flask would add sync workers or extra plumbing for streaming |
| Database | Postgres (Neon) in production; SQLite (aiosqlite) locally and in tests, both through SQLAlchemy 2 async and Alembic | Postgres gives the unique outbox constraint and survives restarts. SQLite lets the 979 tests run with no server; foreign keys are switched on there so it catches the same ordering bugs as Postgres |
| Rate limiting | Our own sliding-window limiter per TMS key, with a write reserve and three priorities (write, read, background) | Relying on the TMS's 429s wastes requests and delays customers; a token bucket allows bursts that the TMS's per-minute window would reject |
| Process model | One service with an in-process worker | A separate queue (Redis or Celery) adds infra for a 5-day pilot. Can split later |
| Channel | Web chat built in (WhatsApp-style) | WhatsApp Business API needs approval. Telegram is a possible stretch |
| Brand customisation | Three switches (tone, outcomes, languages) that pick between reviewed template variants | A free-text brand prompt or custom greeting is more flexible, but it could bring a promise or an unreviewed translation into a customer message |
| Console front end | Plain HTML + JS served by FastAPI, live over SSE | React + Vite looks more polished but adds a Node build stage and a second toolchain; a second free Render service for it would exceed the 750 free hours |
| Live updates | In-memory feed published after each commit (SQLAlchemy hook) | Polling the database from each open tab would keep the free Neon compute awake around the clock; Postgres LISTEN/NOTIFY needs a dedicated connection. One instance makes an in-memory feed enough |
| Model (fallback, off on the deploy) | Opus 5.5 at low effort, configured but not measured | Haiku 5.5 is about 40× cheaper but was not compared; picking the cheapest model blind could cost accuracy on hidden hard cases |
| NLU order | Rules first, Claude only for turns the rules do not understand | Claude on every turn costs more and adds 1–3 s per reply. It also puts more customer text in third-party logs. Rules already get all 300 pilot samples right |
| Refusals | Server-side fallbacks (`fallbacks: "default"`); a refusal or error means "unclear" | Without fallbacks, a refusal on a harmless message would make the bot ask again for no reason |
| STOP scope | `OPT_OUT_SCOPE=phone` in production, `shipment` on the demo | Phone scope is what legal asks for. In the sandbox every NDR shares one phone, so phone scope would make one STOP silence every test |
| Address city | The city the customer names; else the NDR's city when the new pincode is in the same postal district; else the city of a known pincode prefix; else the NDR's city | The sandbox pincode check returns no city. The prefix table covers 15 big cities, so a move to an unlisted district keeps the NDR's city text; the confirmation shows it, and the customer can say no |
| Exact-once locks | One asyncio lock per conversation and per NDR, plus the DB unique key | A distributed lock needs Redis. One instance is enough for the pilot, and the unique key still covers several instances |
| Hosting | Render free web service + Neon free Postgres, kept awake by the app pinging its own public `/livez` | A paid always-on plan (about $13/month) avoids cold starts and quotas, but there is no budget. The self-ping, and jobs that send no SQL when idle, keep both within their free limits. A self-ping cannot restart an instance Render has stopped, so an hourly GitHub check (and ideally an external monitor) backs it up |
| Feed polling | Tail (page 1 and the last 2 pages) each minute, full sweep each 30 min | A full sweep every minute needs 41 requests, more than the 30-a-minute budget. A webhook alone drops events |
| Backlog age | `INGEST_MAX_AGE_HOURS` (48; the demo deploy uses 2) | Contacting 4-day-old NDRs floods the ops queue with no-reply handoffs for parcels that are probably already going back |
| Reminder on eval conversations | Sent and stored, visible in `GET /api/eval/conversations/{id}` | The eval API has no push channel. The reply to the next message is never mixed with an old reminder |
| Throughput per TMS key | About 3 TMS requests per conversation, so roughly 6 conversations a minute per key once the caller's own requests are counted | Queueing in our limiter beats a 429. Below the limit, replies take a fraction of a second |

---

## 9. What production would need

The pilot is built to be correct on one free instance. This is what would change before real customers
use it, in order. Everything below was checked in the code; none of it is built.

**What stays the same.** The one-write guarantee (a fixed idempotency key, a unique outbox row, and a
read-back when every retry has failed) already works across several instances, because the guarantee lives in
Postgres and the TMS, not in memory. Customer text stays templated, and PII masking and opt-out
checks stay where they are.

### Before the first real customer

| Today (pilot) | Production | Why |
|---|---|---|
| A WhatsApp-style **web chat**. Nothing sends the customer its link; the console shows it | The WhatsApp Business Platform through a provider. The first message to a customer must be a pre-approved template carrying the failure reason. Free-form replies are allowed only within 24 hours of the customer's last message | The brief's channel. Our replies are already fixed templates, so getting them approved is a review, not a rewrite |
| **Render free**: sleeps after 15 idle minutes and takes about 50 s to boot. Kept awake by pinging its own `/livez`, with an hourly GitHub check as backup | A paid always-on instance with a health check and automatic restart | The poller, reminders and outbox retries run inside the web process. While it sleeps, nobody is contacted, and the 30-minute contact target cannot hold |
| **No alerting.** Logs go to stdout only. The overnight outage on 22–23 Dec and an invalid TMS key on 23 Dec (the poller got 401s) were found by hand | Alerts on: an outbox row still `PENDING` after 10 minutes (the customer was told it is being confirmed), any TMS 401, no poller pass in 5 minutes, an error rate above normal, and the oldest open handoff | A booking stuck in the outbox, or a dead key, silently stops rescues |
| **One `SESSION_SECRET`** derives the Fernet key (stored TMS keys and phone numbers), the cookie signature, chat links and the webhook path | Separate keys from a secret manager, with rotation (Fernet supports several keys during a switch-over) | Today, changing the secret logs everyone out and makes every stored TMS key and phone number unreadable |
| **Console logins** come from `CONSOLE_USERS`. Passwords are scrypt-hashed. The two demo logins are published on purpose. Login attempts are not rate-limited | Company single sign-on for the 40-person desk, one account per person, and a limit on failed logins | Every takeover and hand booking is already recorded with the person who did it; that is only useful with real identities |
| **Data is kept forever**: encrypted phone numbers, addresses, transcripts. Chat links never expire | A retention period agreed with legal, then delete or anonymise; chat links expire when the conversation closes | Legal already restricts where phone numbers and addresses may go. How long we keep them is the next question |
| `OPT_OUT_SCOPE=shipment` on the demo | `phone` (the default) | In the sandbox every NDR has the same phone number. Real STOPs must silence the person, not one parcel |

### Before a second instance or more volume

| Today (pilot) | Production | Why |
|---|---|---|
| **State in memory**: one lock per conversation and NDR, the TMS rate limiter, the live console feed, seed state and the poller's cache | Row locks in Postgres (`SELECT … FOR UPDATE`) for conversations, a shared rate limiter (one Postgres row or Redis per key), an advisory lock so only one instance runs the jobs, and `LISTEN/NOTIFY` for the live feed | With two instances, each limiter would allow 30 requests a minute (60 in all, so the TMS answers 429), both would run the poller and reminders, and a console tab would see only one instance's updates. Double booking is still impossible: the unique outbox key covers it |
| A message turn **holds a database connection while it waits for the TMS** (for example, a pincode check). Verified up to 30 chats waiting on one key at once | Make TMS reads before the database session opens, as the opt-out read already is | Above that, the connection pool runs out before the TMS limit does |
| **30 TMS requests a minute per key**, about 3 per conversation, so roughly 6 conversations a minute per key | A higher limit or a batch endpoint for production keys, agreed with the TMS team. Keep the priorities (writes first, then customer reads, then the poller) | With 2,000 brands and 18% of COD orders failing, the TMS limit, not this service, sets the pace |
| The lock table is never pruned: one small lock per conversation stays in memory until a restart | Drop idle locks, or use the Postgres row locks above | Harmless for a pilot; it grows without bound at volume |
| **Neon free**: 100 compute-hours a month, sleeps after 5 idle minutes | A paid plan with always-on compute and point-in-time restore | The jobs were written to send no SQL while idle so that they fit the free plan; an always-on database removes that constraint |

### To prove it works

| Today (pilot) | Production | Why |
|---|---|---|
| **Rules only**, LLM off (no budget). 300/300 pilot samples, but 51/60 on the first run of the holdout and 41/59 on the first tricky run: unseen wording is where it misses | Turn on the masked Claude fallback for turns the rules do not understand, and compare its accuracy and cost with the eval before keeping it | A miss is never unsafe (nothing is written without a clear yes), but every "Sorry, I didn't understand" costs a rescue |
| **"Saved" means an outcome was booked.** The sandbox has no delivery events | Read the later delivery or RTO record from the TMS for every saved shipment | The client's targets are about results (RTO from 31% to below 24%, re-attempt success above 70%), and a booking is not a delivery |
| Hindi, Hinglish and Tamil templates written by us | A native speaker reviews every template and brand variant before launch | Customers judge the brand by these sentences |

---

## 10. Out of scope for the pilot

- A real WhatsApp or SMS provider
- Payment collection, which belongs to the TMS
- Changing a booking after write-back (goes to a human)
- Courier-side app changes
- Multi-region deploy
- Languages beyond the 4 listed
- A voice call after no reply (stretch bonus only)
