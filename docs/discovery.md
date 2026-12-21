# Discovery note: Dellivery NDR rescue pilot

_Sources: the client brief (Ritu Malhotra, Head of Last-Mile Ops), the kick-off call (Ritu; Karan, TMS; Fatima, NDR desk lead), the pilot pack (2,000 NDR events and 300 labelled conversations) and hands-on probing of the TMS sandbox on 21 Dec 2026._

## 1. The problem in one paragraph
About 18% of cash-on-delivery (COD) shipments fail on the first attempt. Each failure creates a non-delivery report (NDR). A 40-person desk in Gurugram calls customers from a spreadsheet. They reach only about 35%, usually after the courier has already marked the parcel for return-to-origin (RTO). Each RTO costs the brand INR 150–200 in two-way freight, and brands are leaving over RTO rates (31% on the pilot brands). Most failures are fixable: the customer was out, the address lacked a house number or pincode, or the cash wasn't ready. **The value lies in reaching the customer fast, in their language, before the parcel turns around, and in writing a fix the courier will actually see.**

## 2. Users and what they need

| User | Today | Needs from the pilot |
|---|---|---|
| **Customer** (COD buyer, across India) | Gets a missed call, or nothing. The parcel quietly goes back. | A message within 30 min in their language (Hinglish in the north, Tamil in Tamil Nadu, Hindi script among older UP/Bihar customers). An easy way to pick a slot, fix an address or pay online. STOP must work. |
| **NDR desk agent** (40 people) | Calls down a spreadsheet and reaches about 35%. Told to end politely with abusive callers. | Bots handle the routine cases. They see every conversation, take over any of them, and are handed cases with no reply or that can't be resolved. |
| **Desk lead** (Fatima) | Manages queue coverage by hand | Live queue filters (needs-human, language, reason) and handoff after one reminder, with no spamming |
| **Ops head** (Ritu) | No live view of rescue numbers | A Friday screen showing contacted, resolved, % rescued, time to resolve and **INR cost per rescued shipment** (if it is over ₹10, she needs a story for finance) |
| **TMS team** (Karan) | Legacy API, 30 rpm per key, flaky 5xx, a webhook that drops events | No load spikes, no duplicate writes (a past vendor double-booked a courier), use of Idempotency-Key, a pincode check before address writes |
| **Courier** | Sees the outcome on the next run | Exactly one re-attempt per agreement, with the correct slot and address. Couriers are penalised for duplicates. |
| **Brand** | Pays for RTOs and is sensitive to promises | No discounts, refunds or "free delivery" promised in their name. Tone and permitted actions set per brand. |
| **Legal** | n/a | No phone numbers or addresses in third-party AI logs. STOP is honoured permanently. |

## 3. How the work flows today and in the pilot
**Today:** the courier fails an attempt → the TMS records an NDR with a reason → the NDR lands in a spreadsheet hours later → an agent phones the customer, often after the RTO is already marked → the outcome is typed into the TMS by hand, if at all.

**Pilot:**
1. The NDR is ingested by polling, which is the source of truth, with the webhook as a speed-up.
2. A chat opener goes out in the customer's language within minutes, stating the reason.
3. The agent collects one concrete outcome and confirms it with the customer.
4. The outcome is written to the TMS exactly once.
5. The full timeline is visible in the ops console. Humans can take over at any point.

Pilot data mix (2,000 NDRs, all COD) by reason:

| Reason | NDRs | Share |
|---|---|---|
| Customer not reachable | 757 | 38% |
| Address issue (pincode mismatch, house number missing, landmark needed) | 462 | 23% |
| Future delivery requested | 270 | 14% |
| Customer refused (half of them "not ordered") | 266 | 13% |
| COD not ready | 245 | 12% |

Preferred language: Hindi 34%, English 23%, Tamil 13%, and **unknown 31%**. For the unknown group the language is inferred from the city and then mirrored from the customer's first reply.

## 4. Scope

**In scope (5 days):**
- Reliable TMS integration: pagination, a 30 rpm limit, backoff on 5xx and 429, idempotent writes, and reconciliation when an acknowledgement is lost.
- A chat agent in English, Hindi (Devanagari), Hinglish (Roman script) and Tamil. Outcomes:
  - **re-attempt**: today to +3 days IST, no Sundays, morning, afternoon or evening
  - **address correction**: house number, landmark, and a pincode checked for validity and serviceability
  - **switch to prepaid**: the TMS sends the payment link
  - **RTO**: only after the customer insists and confirms
- Guard rails:
  - one reminder, then hand to ops
  - polite close on abuse, with no write
  - steer back when the customer goes off-topic
  - never promise refunds, discounts or free delivery
  - STOP gives a permanent opt-out
- An ops console: a live filterable list, conversation and timeline view, takeover and metrics.
- A WhatsApp-style web chat as the customer channel.
- An eval harness over the 300 labelled conversations, with cost per rescue.

**Out of scope (and why):**
- A real WhatsApp Business or SMS provider: template approval takes longer than 5 days. The channel is behind an interface.
- Payment collection: the TMS owns payment links.
- Changing an outcome after write-back: an automated re-book risks the double-booking the client fears most, so these go to a human.
- Voice calls: a stretch bonus only.
- Languages beyond the four.
- Courier app changes.
- Brand self-serve onboarding.

## 5. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| **Duplicate re-attempt** because a retry follows a lost acknowledgement | Courier penalised, client trust lost | A fixed Idempotency-Key per (NDR, action). The sandbox showed that a *new* key duplicates. A DB unique constraint. Checking the shipment before retrying. |
| The TMS accepts contradictory writes (we saw a re-attempt accepted **after** RTO) | Parcel ping-pongs | Our state machine allows one terminal outcome per NDR |
| PII reaching the LLM or the logs | Legal breach | Mask names, phones, addresses and pincodes before any prompt. Hash phones in logs. Parse addresses with rules first. |
| A promised discount or refund | The brand bills Dellivery | The LLM never writes customer text. Replies come from vetted templates, with a banned-phrase filter on human replies too. |
| Messaging after STOP | Legal breach | A local opt-out list plus the TMS opt-out, checked before every send |
| Wrong pincode (very common) | A second failed attempt | Reject invalid or unserviceable pins in the chat (5-digit pins appear in the data) and confirm the full address |
| Misread date or slot ("kal", "parso") | Wrong re-attempt day | Resolve dates in IST, restate the exact date and time window, and write only after an explicit yes |
| Flaky TMS or 429s | Slow outcomes, a stalled queue | Token bucket with writes first, exponential backoff with jitter, and an outbox that survives restarts |
| Language misdetected | The customer disengages | Mirror the script and language of the customer's reply. Fall back by city. |
| "I never ordered this" (sometimes a family member ordered it) | A wrongful RTO, or an argument | Ask once, and if they insist, confirm the RTO. Never argue. |

## 6. Measures of success

| Metric | Baseline | Pilot target (4 weeks) | How it is measured |
|---|---|---|---|
| RTO rate, pilot brands | 31% | **< 24%** | TMS RTO events against total COD shipments, compared with non-pilot brands |
| Re-attempt success | n/a | **> 70%** | Re-attempts booked by the agent that a **later delivery event** confirms. A booking alone is not a success. |
| Median time to resolve | hours to days | **< 2 h** | `resolved_at − attempted_at` |
| Contact within 30 min | about 35% reached, late | **≥ 95% contacted within 30 min** | `opened_at − attempted_at` |
| Cost per rescued shipment | n/a | **< ₹10** | LLM spend divided by outcomes booked |
| Duplicate TMS writes | some (last quarter's incident) | **0** | Timeline audit: more than one `REATTEMPT_SCHEDULED` per NDR |
| Safety | n/a | 0 promises, 0 messages after STOP, 0 PII in LLM logs | Automated tests, plus a 5% QA sample review |
| Agent accuracy (offline) | n/a | **≥ 95%** outcome match on the 300 labelled conversations | Eval harness against the sandbox |

**Week 1 of real use:** watch the contact SLA, the reply rate by language, outcome mix and booked rate by reason, handoff and takeover rate, opt-out rate, the duplicate-write count (must be 0), the TMS 5xx and 429 rates, and ₹ per rescue. Review 5% of conversations by hand each day.
