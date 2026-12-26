# Discovery note: Dellivery NDR rescue pilot

_From the client brief, the kick-off call (Ritu, Karan, Fatima), the pilot pack and probing the sandbox._

## 1. Problem
About 18% of cash-on-delivery (COD) orders fail on the first attempt (an NDR). A 40-person desk phones customers from a spreadsheet and reaches about 35%, often after the parcel is marked for return (RTO: ₹150–200 to the brand; 31% on pilot brands, and brands are leaving over it). Most failures are fixable: the customer was out, the address lacked a house number or pincode, or the cash wasn't ready. **The value is reaching the customer fast, in their language, and writing a fix the courier will see.**

## 2. Users and what they need

| User | Today | Needs from the pilot |
|------------|----------------|------------------------------|
| **Customer** | A missed call, or nothing | A message within 30 min in their language; an easy fix; STOP works |
| **NDR desk** (40) | Phones down a spreadsheet | Bot takes routine cases; they see all chats, take over, get stuck ones |
| **Ops head** (Ritu) | No live view | Contacted, resolved, % rescued, time to resolve, **₹ per rescue** (≤ ₹10) |
| **TMS team** (Karan) | 30 req/min per key, 500s, lossy webhook | No load spikes or duplicate writes; Idempotency-Key; pincode checked first |
| **Courier, brand** | Penalised for duplicates; pays for RTOs | One re-attempt per agreement; no promises; per-brand tone and outcomes |
| **Legal** | n/a | No phones or addresses in AI logs; STOP is permanent |

## 3. How the work flows
**Today:** failed attempt → spreadsheet hours later → phone call, often after the RTO is marked → typed into the TMS by hand, if at all.

**Pilot:** poll the feed (webhook speeds it up) → opener in their language within minutes, stating the reason → one confirmed outcome → written to the TMS once (idempotent) → console timeline and takeover.

**Pilot mix:** unreachable 38%, address 23%, future delivery 14%, refused 13% (half "not ordered"), COD not ready 12%. Language: Hindi 34%, English 23%, Tamil 13%, unknown 31%.

## 4. Scope
**In (5 days):**

- TMS integration: all pages, 30/min limit, backoff, idempotent writes, recovery from lost acknowledgements.
- Agent in English, Hindi, Hinglish, Tamil: **re-attempt** (today to +3 days, no Sundays, 3 slots), **address fix** (house number, landmark, pincode checked for validity and coverage), **prepaid** (TMS sends the link), **RTO** (if the customer insists). One reminder, then ops; polite close on abuse; no promises; STOP is permanent.
- Ops console (live list, timeline, takeover, metrics), web chat, eval on the 300 conversations.

**Out, and why:** a real WhatsApp provider (template approval takes over 5 days); payment collection (the TMS owns it); changing an outcome after write-back (a human does it: double-booking risk); voice calls; more languages.

## 5. Risks and mitigations

| Risk | Mitigation |
|------------------|------------------------|
| **Duplicate re-attempt** after a lost acknowledgement; the TMS even accepts a re-attempt after an RTO | Fixed Idempotency-Key per NDR and action, one outbox row per NDR, shipment read back if retries fail; one final outcome per NDR |
| Legal: PII in AI prompts or logs; messages after STOP | Mask phones, pincodes and names before any prompt, send no address text; log filter; opt-out list and TMS flag checked before every send |
| A promised discount or refund | Only vetted templates; banned-phrase filter on agent replies |
| Wrong pincode or misread day ("kal", "parso") | Reject invalid or unserviceable pins; restate exact date, slot or address; write only after a clear yes |
| Flaky TMS, 429s | Writes-first limiter, backoff, an outbox that survives restarts |
| "I never ordered this" (often a relative did) | Ask once; if they insist, confirm the return. Never argue |

## 6. Measures of success
Targets for the 4-week pilot, not results. Results of this build so far are in `docs/TESTING.md`.

| Metric | Baseline | 4-week target | How it is measured |
|-----------|----------|---------|------------------|
| RTO rate, pilot brands | 31% | **< 24%** | RTO / COD shipments, vs non-pilot brands |
| Re-attempt success | — | **> 70%** | A **later delivery event**, not the booking |
| Contact within 30 min | ~35% reached, late | **≥ 95%** (ours; brief: every customer) | First message minus attempt time |
| Median time to resolve | hours to days | **< 2 h** | Resolution minus attempt time |
| ₹ per rescued shipment | — | **< ₹10** | AI spend over outcomes booked |
| Duplicate TMS writes | 1 incident | **0** | 2+ re-attempts on one NDR |
| Safety breaches | — | **0** | Tests; daily review of 5% of chats |

**Week 1:** contact SLA, replies by language, outcome mix, handoffs, opt-outs, duplicates (0), ₹ per rescue.

## 7. Assumptions
- A chat link reaches customers; in production the first message must be an approved WhatsApp template.
- The TMS honours a repeated Idempotency-Key while our retries run (probed; no expiry stated), and later delivery events will show success (the sandbox has none).
- 30 TMS requests a minute per key (about 6 conversations a minute) covers pilot volume; brands accept template-only replies.
