# Architecture: Dellivery NDR Rescue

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
    TC["TMS client: token bucket per key, backoff + jitter, Idempotency-Key, reconcile"]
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

**Proposed stack:**

- **Backend:** Python 3.12 + FastAPI, with SQLAlchemy and Alembic on Postgres.
- **Front end:** React and Vite for the ops console and the customer chat, served as static files by FastAPI.
- **Live updates:** Server-Sent Events (SSE).
- **Background jobs:** the poller, reminder and outbox jobs run inside the same process (one asyncio worker loop, with a Postgres advisory lock so only one instance runs them).
- **Deploy:** one always-on Docker container on Render (starter plan, Singapore region) plus Render Postgres, defined in `render.yaml`. Database access goes through psycopg 3. Unit tests run on SQLite: the schema uses only portable column types (JSON rather than JSONB or ARRAY), so the same models and migrations work on both.

Vercel-only hosting was rejected. The service needs a long-running poller and timers, and the live link must answer the evaluator with no cold start until 31 Jan.

---

## 2. Facts about the TMS sandbox (verified by probing on 2026-12-21)

| Behaviour | Observed | Design consequence |
|---|---|---|
| Auth | `Authorization: Bearer <key>`. Missing key returns 401 `UNAUTHORIZED` | Keys are per tenant. The eval endpoint passes its own `tms_api_key`, so the TMS client is built **per key** |
| Pagination | `{data, page, per_page, total, next_page}`. `per_page` is capped at 50. `next_page: null` on the last page | Walk pages until `next_page` is null. 2,000 NDRs take 40 requests |
| Filter | `GET /v1/ndr?awb=` returns the NDR for one shipment | The eval start endpoint makes one call to load its NDR |
| Rate limit | 30 requests per minute per key, then 429 with `Retry-After` | Token bucket per key. Writes get priority over the poller. Honour `Retry-After` |
| Faults | 5xx at random ("retry 5xx") | Exponential backoff with jitter, capped attempts, then the job is parked in the outbox |
| Idempotency | The **same** `Idempotency-Key` replays the first response (`idempotent-replay: true`), even if the body differs. A **new** key creates a **duplicate** `REATTEMPT_SCHEDULED` timeline event | The key is fixed per (NDR, action): `ndr:{ndr_id}:{action}:v1`. It is never regenerated on retry |
| State guard | The TMS **accepts a re-attempt after `RTO_CONFIRMED`** | Our state machine enforces "one terminal outcome per NDR". The TMS cannot be relied on for this |
| Re-attempt validation | 422 `BAD_DATE` ("between today and today+3", no Sunday, IST). 422 `BAD_SLOT` | Validate locally first. Treat 422 as permanent, never retry it |
| Pincode | `GET /v1/pincodes/{pin}` returns `{valid, serviceable}`. A 5-digit pin gives `valid:false`. Some valid pins are `serviceable:false` | Reject invalid or unserviceable pins in the chat and ask again. This is also the "courier coverage" bonus |
| Address write | Body `{line1, landmark, city, pincode}`. Unserviceable pin returns 422 `NOT_SERVICEABLE` | `city` comes from the NDR record |
| Prepaid | `{mode:"prepaid"}` sets `payment_mode: PREPAID_PENDING` and returns a `payment_link` | Send the link to the customer. Never mention discounts |
| Shipment | `GET /v1/shipments/{awb}` returns `status, next_attempt, opted_out, timeline[]` | Used to **reconcile** after an ambiguous write and to merge the TMS timeline into ours |
| Test data | `POST /v1/sandbox/ndr {reason_code, language, customer_name}` creates a fresh NDR | The eval harness creates one NDR per sample conversation |

---

## 3. Exactly-once write-back (the "lost acknowledgement" case)

The required guarantee: even if the TMS saves a booking and its reply is lost, the final TMS record shows **one** re-attempt.

1. **Customer confirms.** In one DB transaction, the orchestrator inserts an `outbox` row with `UNIQUE(ndr_id)` and the idempotency key `ndr:{ndr_id}:{action}:v1`. It also appends a `OUTCOME_CONFIRMED` event to the timeline. A second confirmation, a duplicate HTTP request or a race between two workers hits the unique constraint and does nothing.
2. **Worker sends the write** with that key. It retries 5xx, timeouts and 429 with backoff and the **same key**.
3. **If the result is ambiguous** (timeout or 5xx after the request may have landed), the worker calls `GET /v1/shipments/{awb}` before retrying. If the TMS already shows the outcome (`status == REATTEMPT_SCHEDULED` with the same date and slot, for example), the write is marked `CONFIRMED_BY_RECONCILE` and nothing more is sent.
4. **On 2xx**, the outbox row becomes `DONE` and timeline events `TMS_WRITE_OK` and `SHIPMENT_STATUS` are added. **On 4xx**, it becomes `FAILED_PERMANENT` and the case goes to the ops queue. 4xx errors are never retried.
5. **Change of mind after a write** (for example, a new slot) is **not** automated in the pilot. It goes to a human. Same-key replay would ignore a new body, and a new key would double-book.

The eval endpoint runs step 2 synchronously, with a bounded budget of about 20 s, so its reply is sent only after the write-back has finished, as the brief requires. Background traffic uses the same code through the worker.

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
  COLLECTING --> HUMAN: agent takeover (any state)
  HUMAN --> COLLECTING: agent releases
```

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
| Off-topic ("who won the match?") | Steer back to the delivery. After 2 off-topic messages, hand off | none |
| Abusive | Close politely without arguing. Offer the ops contact | **none** |
| `STOP` (and local equivalents) | Call opt-out, confirm once, never message again. **Not** treated as a refusal | `opt-out` |
| No reply | One reminder, then hand to ops. Silence never counts as consent | none |

### NLU strategy: hybrid, safety first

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
- **Opening language:** `preferred_language` from the NDR. If it is null, use a city default (Chennai/Coimbatore → `ta`, Hindi belt → `hinglish`, others → `en`). From the first customer reply onward, mirror the language they write in.

### Model and cost

- **Default:** `claude-opus-5-5` at effort `low`, with prompt caching on the fixed system prompt and schema. Each conversation makes about 1–2 LLM calls, because the "yes" turn is handled by rules.
- **Rough estimate:** about 1.5K input and 0.5K output tokens per call, so about $0.016 per call, about ₹3 per conversation and about **₹4–6 per rescued shipment**. That is under the ₹10 target.
- **Alternative:** `claude-haiku-5-5` costs about 40× less. Whether to switch is decided by **measured** eval accuracy, not assumed.
- Every call is logged in `llm_calls` with token counts and INR cost, and the console shows **INR per rescued shipment**.

---

## 5. Privacy and safety (M6)

| Risk | Control |
|---|---|
| Phone or address reaching a third-party LLM | Before any prompt, known PII (name, phone, address line, pincode from the NDR) is replaced with placeholders. Regex masks 10-digit phones, emails and 6-digit pins in customer text. **Address replies** are parsed by rules first. The LLM fallback sees only number-masked text (`Flat <N1>, ... pincode <PIN1>`) and the values are put back afterwards on our side |
| PII in logs | A structured logger with a masking filter. Phones are hashed (`sha256(salt+phone)`). Request and response bodies are never logged raw |
| False promises | Templated replies, a banned-phrase filter (refund, discount, % off, free delivery, cashback, in 4 languages), and the LLM is never allowed to generate customer-facing text |
| Messaging after STOP | An `opt_outs` table keyed by phone hash is checked before **every** outbound message, plus the TMS `opted_out` flag |
| Double-booking | Section 3 |
| Prompt injection from customer text | The LLM output is a schema with a fixed set of intents. No tools have side effects inside the LLM. Every write needs a deterministic confirmation step |

---

## 6. Data model (Postgres)

```mermaid
erDiagram
  TENANT ||--o{ NDR : has
  BRAND_SETTINGS ||--o{ NDR : configures
  NDR ||--o| CONVERSATION : drives
  CONVERSATION ||--o{ MESSAGE : contains
  NDR ||--o{ TIMELINE_EVENT : records
  NDR ||--o| OUTBOX_WRITE : "one outcome"
  CONVERSATION ||--o{ LLM_CALL : costs
  USER ||--o{ MESSAGE : "agent-sent"

  TENANT { text id PK; text name; bytea tms_api_key_enc }
  NDR { text ndr_id PK; text awb; text tenant_id FK; text brand; text reason_code; text courier_remark; int attempt_no; timestamptz attempted_at; int cod_amount; text customer_name; text phone_enc; text phone_hash; text preferred_language; jsonb address; jsonb items; text tms_status; timestamptz ingested_at }
  CONVERSATION { uuid id PK; text ndr_id FK; text state; text language; text channel; text controller "bot|human"; uuid assigned_user; jsonb draft_outcome; text final_outcome; int offtopic_count; timestamptz opened_at; timestamptz first_reply_at; timestamptz reminder_at; timestamptz resolved_at }
  MESSAGE { uuid id PK; uuid conversation_id FK; text sender "bot|customer|agent|system"; text text; text text_masked; timestamptz created_at }
  TIMELINE_EVENT { bigserial id PK; text awb; text ndr_id; timestamptz at; text type; text actor; jsonb payload }
  OUTBOX_WRITE { uuid id PK; text ndr_id UK; text action; jsonb payload; text idempotency_key UK; text status; int attempts; timestamptz next_try_at; text last_error; jsonb tms_response }
  LLM_CALL { uuid id PK; uuid conversation_id FK; text model; int input_tokens; int output_tokens; int cache_read_tokens; numeric cost_inr; int latency_ms }
  BRAND_SETTINGS { text brand PK; text tone; text[] allowed_actions; text[] languages }
  OPT_OUT { text phone_hash PK; timestamptz at; text source }
  USER { uuid id PK; text email; text role "agent|ops_head"; text password_hash }
```

- `TIMELINE_EVENT` is **append-only**. Types include `NDR_INGESTED`, `MSG_OUT`, `MSG_IN`, `REMINDER_SENT`, `OUTCOME_PROPOSED`, `OUTCOME_CONFIRMED`, `TMS_WRITE_ATTEMPT`, `TMS_WRITE_OK`, `TMS_WRITE_RECONCILED`, `TMS_WRITE_FAILED`, `HUMAN_TAKEOVER`, `HUMAN_RELEASE`, `OPTED_OUT`, `HANDED_OFF` and `CLOSED`. The console shows this merged with the TMS `timeline[]`.
- **Metrics:**
  - contacted = conversations with an opener sent
  - time to first contact = `opened_at − attempted_at`, shown as the median and as % within 30 min (the client's headline ask)
  - resolved = state in {RESOLVED, OPTED_OUT, CLOSED_POLITE}
  - **saved** = RESOLVED with action ∈ {reattempt, address, prepaid}. The outcome is *booked* in the TMS, and this is the "% rescued" in M5.
  - **delivered** = saved shipments that a **later TMS delivery event** confirms as delivered. This is the true re-attempt success (> 70% target). Per PDF p5, a booked slot alone does not prove success. The sandbox emits no delivery events, so this metric is defined and wired but only fills in production.
  - % rescued (booked) = saved / contacted
  - time to resolve = `resolved_at − attempted_at`, shown as the median
  - INR per saved shipment = Σ `llm_call.cost_inr` / saved

---

## 7. Operations console (M5)

- **Shipment list.** Live over SSE. Filters: state, reason, brand, language, city, "needs human" and "opted out". Sorting by age.
- **Conversation view.** Chat transcript, NDR details (PII visible only to logged-in staff), the merged timeline and the outbox status.
- **Takeover.** "Take over" sets the controller to human and the bot goes silent. The agent types replies (still checked by the banned-phrase filter and STOP rules) or triggers the same write actions through confirm buttons. "Release" hands back to the bot.
- **Metrics strip.**
  - contacted, and % contacted within 30 min
  - resolved
  - % rescued (booked)
  - delivered (when delivery events exist)
  - median time to resolve
  - INR per saved shipment
  - handoffs
  - opt-outs
- **No-reply visibility.** The reminder and the handoff appear as timeline events. The live demo deploy uses `REMINDER_AFTER_MINUTES=2` so evaluators can watch it happen.
- **Roles.** `agent` and `ops_head`. Session-cookie auth. Test logins are in the README.

---

## 8. Design trade-offs

| Decision | Chosen | Rejected / why |
|---|---|---|
| Who writes the customer-facing text | Templates (LLM only extracts and picks from a wide intent set) | A free-form LLM reply is more natural but can promise discounts and is harder to test. Brands are "touchy about promises". The wide intent set (corrections, multi-intent, questions about the item, unclear input) handles hard cases without free text |
| Ingestion | Poll as the source of truth, webhook as a speed-up | Webhook only: Karan says it drops events |
| Exactly-once | Fixed idempotency key, plus a DB unique constraint, plus reconcile-before-retry | Key per request: proven to double-book in the sandbox |
| Changing an outcome after write-back | Hand to a human | Automating it risks a second booking, because a same-key replay ignores the new body |
| Address extraction | Rules first, LLM on masked text as fallback | LLM on raw text: legal forbids addresses in AI logs |
| Process model | One service with an in-process worker | A separate queue (Redis or Celery) adds infra for a 5-day pilot. Can split later |
| Channel | Web chat built in (WhatsApp-style) | WhatsApp Business API needs approval. Telegram is a possible stretch |
| Model | Opus 5.5 at low effort, measured against Haiku 5.5 by the eval | Picking the cheapest model blind could cost accuracy on hidden hard cases |

---

## 9. Out of scope for the pilot

- A real WhatsApp or SMS provider
- Payment collection, which belongs to the TMS
- Changing a booking after write-back (goes to a human)
- Courier-side app changes
- Multi-region deploy
- Languages beyond the 4 listed
- A voice call after no reply (stretch bonus only)
