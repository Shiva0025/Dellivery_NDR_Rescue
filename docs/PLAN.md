# 5-day build plan

**Deadline:** Sun 27 Dec 2026, 11:59 PM IST. The links lock once you submit.

**Hard rules from the submission form:**

- The repo is **public**, created after 21 Dec 12 AM, with **commits on each of the 5 days**.
- There are **no secrets** in the repo or its history. Use `.env.example` only, plus `gitleaks` before each push.
- The live link works in **incognito**, **without me**, and **stays up until 31 Jan**.
- README.md has setup, `.env.example`, test logins, feature status and the AI usage log.
- ARCHITECTURE.md has a diagram, the data model and trade-offs.
- The required endpoint paths and field names are kept **exactly**: `POST /api/eval/conversations`, `POST /api/eval/conversations/{id}/messages`.
- A 3-line summary (max 600 chars) goes into the form, and the AI interview starts from it.

## Scoring map (100 core points + 30 bonus)

| Area | Pts | Where it is covered |
|---|---|---|
| Discovery and scoping | 10 | `docs/discovery.md` (Day 1) |
| TMS integration | 15 | `app/tms/` with a fake-TMS fault tests suite (Days 1–2) |
| Conversation agent | 20 | State machine, NLU and templates, plus the 300-conversation eval (Days 2–3) |
| Write-back | 15 | Outbox, reconcile and timeline (Day 3) |
| Ops console | 15 | HTML + JS console served by FastAPI, live over SSE, with takeover, manual outcomes and metrics (Day 4) |
| Safety | 10 | Masking, banned phrases and opt-out (Days 2–3) |
| Engineering | 15 | Deploy on Day 1, CI tests, docs (all days) |
| Bonus | +30 | Pincode coverage check and Tamil/Hindi script replies (nearly free), voice call (stretch) |

## Day-by-day

### Day 1: Mon 21 / Tue 22 Dec. Foundations and a live skeleton
- [x] Create the GitHub repo with README, ARCHITECTURE, PLAN and `.gitignore`. Copy in the pilot data. Add a gitleaks pre-commit hook and a CI scan. _(Private while it was built; made public for submission.)_
- [x] Write `docs/discovery.md` (M1, at most 2 pages):
  - the users (NDR desk agent, desk lead, ops head, customer, courier, brand)
  - today's flow and its pain points
  - risks (double-booking, PII, promises, STOP, flaky TMS)
  - what is in and out of scope
  - success metrics (RTO 31% → < 24%, re-attempt success > 70%, median TTR < 2 h, ₹/rescue < 10, contact within 30 min)
- [x] Scaffold FastAPI, Postgres and Alembic with the data model from ARCHITECTURE §6. Migration up and down verified on Postgres 16.
- [x] TMS client (M2). Verified against the real sandbox: all pages read, random 500s retried, no 429s.
  - a sliding-window limiter per key (30 rpm, writes have priority)
  - backoff with jitter on 5xx, timeouts and 429 (`Retry-After`)
  - a page walker
  - a fixed Idempotency-Key per write
  - no retry on 4xx
- [x] A **fake TMS** for tests that injects 500s, 429s and "commit then 500" (the lost acknowledgement). 27 tests pass.
- [x] Deploy the skeleton and confirm `/healthz` works in incognito. _(Done on Day 3, on free tiers: Render web service at https://dellivery-ndr-rescue-n3be.onrender.com with Neon Postgres in Singapore. Kept awake by the app pinging its own public `/livez` every 5 minutes since 23 Dec, after GitHub's 10-minute keep-warm schedule ran only twice overnight and the service fell asleep; `keep-warm.yml` is now an hourly backup. 20/20 eval conversations against the live URL.)_

### Day 2: Wed 23 Dec. The conversation engine (done on Tue 22 Dec)
- [x] Reviewed the Day 1 code and fixed 12 bugs, each with a regression test in `tests/test_review_regressions.py`. Migration 0002 was checked on SQLite and Postgres 16.
- [x] State machine (ARCHITECTURE §4) with persistence.
- [x] Rules fast path: STOP, yes/no in 4 languages, script and language detection, pincode regex, abuse lexicon.
- [x] Relative-date resolver in IST: today/tomorrow/day after in en, hi, hinglish and ta. Sunday is skipped and the window is 3 days.
- [x] LLM extractor (Claude, structured output) on **masked** text, plus logging of `llm_calls` cost.
- [x] Reply templates in 4 languages, in native script, plus the banned-phrase filter. Brand name in every opener. Per-brand tone settings are G2 (done on Day 5).
  - Openers for each reason code. NOT_REACHABLE asks "do you still want it?" (PDF p5).
  - Slot offers name a concrete window (`SLOT_WINDOWS`, e.g. "evening 4–7 PM").
- [x] Wide intent set (ARCHITECTURE §4). Tests cover:
  - a correction during confirmation ("no, evening instead"), which must give exactly one write with the corrected slot
  - multi-intent
  - questions about the item or amount
  - unclear input, which gets a clarifying question
- [x] `POST /api/eval/conversations` and `/messages` behind `EVAL_ENDPOINTS_ENABLED`.
- [x] Replay of all 300 samples through the eval API against the fake TMS on a fixed clock: 300/300 (`tests/test_replay_samples.py`).
- [x] Live check: 8 scenarios against the real sandbox, plus the production Docker image on Postgres.

### Day 3: Thu 24 Dec. Write-back, ingestion and the eval (done on Tue 22 Dec)
- [x] Outbox with a unique key per NDR, a read-back (reconcile) when every retry fails, and the eval path waiting synchronously (bounded) for write-back (M4).
- [x] Append-only timeline, merged with the TMS `timeline[]`.
- [x] Poller (all pages, dedupe) and a webhook receiver. The 30-min contact SLA is met by sending the opener on ingest.
- [x] Reminder and handoff scheduler. Opt-out flow (TMS plus local), confirmed once.
  - The live deploy uses `REMINDER_AFTER_MINUTES=2` so the reminder can be seen.
  - The reminder and the handoff show up as timeline events.
  - Optional: a read-only `GET /api/eval/conversations/{id}`. It is an extra endpoint and leaves the required ones untouched.
- [x] **Eval harness (G1):** for each of the 300 samples, create an NDR with `POST /v1/sandbox/ndr` using the matching reason and language, drive `/api/eval`, then read the TMS shipment and compare it with gold. Spread the load over several tenant keys because of the 30 rpm limit. Output accuracy by action and language, a confusion table and ₹ per rescue.
- [x] Iterate on the failures until accuracy is ≥ 95%. Live pilot run on the production image: 300/300 (rules only, LLM off), reply median 0.17 s ([report](eval/pilot-300-live-2026-12-22.md)).
- [x] Extra: 60 holdout conversations with new phrasings, gold fixed before the first run: 51/60 (85%) at first. The 4 causes are fixed and the set is now a regression test, so it no longer measures unseen messages.

### Day 4: Fri 25 Dec. Ops console and customer chat
- [x] **Decided 23 Dec:** keep the 2 h ingest window and add a "seed demo NDRs" button; build the console as plain HTML + JS served by FastAPI (no build step, same free service). Background: the demo ingest window (the deploy uses 2 h for now). With `INGEST_MAX_AGE_HOURS=24` and 2-minute reminders, a fresh sandbox key gave 381 web chats, all `HANDED_OFF` within minutes (a 2 h window gave 27). That would swamp the console and its metrics. Choose the window, or seed the demo on purpose, before building the console.
- [x] Login with 2 test users and their roles.
- [x] Live shipment list with filters (SSE), conversation view, merged timeline and outbox status.
- [x] Takeover and release. Agent replies go through the safety filter. Manual action buttons use the same outbox.
- [x] Metrics strip:
  - contacted, and % within 30 min
  - resolved
  - % rescued (booked)
  - delivered
  - median TTR
  - ₹ per saved shipment
  - handoffs
  - opt-outs
- [x] WhatsApp-style customer chat page (`/chat/{token}`) and a demo "seed NDRs" button (up to 8 per click, cooldown: each costs 2 requests from the key's 30 a minute).
- [x] Brand settings page (G2): tone, allowed actions, languages. _(Moved to Day 5 and built on 23 Dec, committed 24 Dec: it changes what the engine does, and every reply of the 300 + 60 replays stays identical with the defaults.)_

### Day 5: Sat 26 Dec. Hardening and docs
- [x] Tests (built on Days 1–5, 979 in all):
  - TMS client fault tests
  - date resolver table tests
  - the state machine
  - PII masking (assert no phone or pincode in a prompt or log)
  - the banned-phrase filter
  - idempotency (the same confirm twice, or a lost acknowledgement, gives one booking)
- [x] CI with GitHub Actions running the tests and gitleaks (since Day 1).
- [x] Final README (setup, test logins, feature status, AI usage log) and ARCHITECTURE.
- [x] Bonus polish: the pincode coverage message (plus an honest answer to "where do you deliver?" and the right city for a new address), native-script replies. The voice call (stretch) is not built.
- [x] **Live demo script** ([`docs/DEMO.md`](DEMO.md)). The bonus only counts when "demonstrated live" (PDF p4), so the script covers:
  - (a) an address chat where an **unserviceable** pincode is rejected (560100, 400001 or 600001 on the sandbox), the customer asks "where do you deliver?" and gets an honest answer, then a valid one in another city (560038 or 110033) is accepted and confirmed with that city
  - (b) a Tamil-script and a Hindi-script conversation ending in a booked re-attempt
  - (c) STOP, then no further messages
  - (d) a no-reply case where the reminder, then the handoff, appear in the console
  - (e) takeover and release
  - (f) the voice call, if built
- [x] Prepare the walkthrough (below; written up in [`docs/WALKTHROUGH.md`](WALKTHROUGH.md)).
- [x] Local load test ([`docs/LOADTEST.md`](LOADTEST.md)): Postgres in Docker and the fake TMS with the sandbox's faults; no Neon, Render or sandbox. It found a crash when conversations start at once with a new TMS key (fixed).

### Sun 27 Dec: buffer and submit (before 11:59 PM IST)
- [ ] Incognito run of the live link: console login, a chat that ends in a re-attempt, eval endpoints by curl.
- [ ] Run `gitleaks detect` on the whole history. Make the repo public. Fill in the form and submit.

## Walkthrough prep
1. **Role-play, "a wrong reschedule".** Find the case from the timeline: what the customer said, what was extracted, what was confirmed, what was written and with which idempotency key. Then name the fix: a template or resolver fix plus a regression test. Also say what we change in the process (a human-only path for changing outcomes).
2. **Scope.** What was prioritised: correctness of write-back, safety and the eval. What was left out and why: real WhatsApp, voice, and changing outcomes after write-back.
3. **Rollout, week 1 metrics:**
   - contact rate within 30 min
   - reply rate by language
   - booked ("saved") rate by reason
   - re-attempt success: actual deliveries from later TMS delivery events. A booked slot only proves a re-attempt was scheduled (PDF p5).
   - RTO rate against a control group of pilot brands
   - median TTR
   - handoff and takeover rate
   - opt-out rate
   - duplicate-write count (must be 0)
   - TMS error and 429 rates
   - ₹ per rescue
   - a sample QA review of 5% of conversations

## Draft "What you built, in 3 lines" (≤ 600 chars)
> A multilingual (EN/HI/Hinglish/Tamil) chat agent that reaches every Dellivery NDR customer within 30 min, agrees on a fix (new slot, pincode-checked address, prepaid, or confirmed RTO), and writes it exactly once to the flaky TMS, with idempotency keys, reconcile-on-lost-ack and a full timeline. FastAPI + Postgres, with a live ops console for takeover and metrics; rules-first NLU (an optional Claude fallback sees only PII-masked text), and templated replies make discount promises impossible. Next: WhatsApp Business API, voice fallback, and outcome changes.

## Open decisions (confirm before Day 1 coding)
- Stack: Python/FastAPI; the console and web chat are plain HTML + JS served by FastAPI (decided 23 Dec instead of React).
- Host: Render's free web service, kept awake by pinging its own public `/livez` every 5 minutes, with Neon's free Postgres (Render's free Postgres expires after 30 days). No budget, so the agent runs on rules only.
- LLM: Opus 5.5 at low effort by default. Switch to Haiku 5.5 only if the eval shows equal accuracy.
