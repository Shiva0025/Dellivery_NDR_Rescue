# Walkthrough notes

The brief asks for three things in the walkthrough (p4): explain a wrong reschedule to Dellivery's
operations head, explain the scope of the five days, and say what we would measure in the first week.

## 1. Role-play: a wrong reschedule

The case is real. It came from testing the live site on 23 Dec, before any real customer used it.

### What happened

An "address issue" NDR. The courier could not find the house.

| Customer | Bot | What the bot understood |
|---|---|---|
| `26/C, Electronics City Phase 1, Hosur Road, Bengaluru – 560100, opposite Infosys Gate 10` | "Sorry, we don't deliver to pincode 560100 yet. Could you share another address, or should we return the order?" | An address. The TMS said 560100 is valid but **not served**, so it was turned down. Correct |
| `where do you deliver?` | "Which day suits you? We can come today, tomorrow, ..." | **Wrong.** The sentence contains "deliver", which the rules read as "deliver it again". The draft switched from *address change* to *re-attempt*, at the **old** address |
| `i mean address ?` | "Which day suits you? ..." | Still a re-attempt: "address" alone did not switch back |

Had the customer then said "tomorrow" and "ok", the bot would have booked a re-attempt to the address
the courier had already failed to find: a wasted trip, a penalty risk and most likely an RTO.

### How we find it

Everything is on the shipment's timeline in the console (conversation view). Our events and the TMS's
own `timeline[]` are merged in time order:

1. The customer's messages and the bot's replies, word for word.
2. `PINCODE_REJECTED` (valid pincode, not served).
3. What was **extracted**: the draft outcome changes from `address` to `reattempt` on "where do you deliver?".
4. What was **confirmed**: the confirmation the customer said yes to ("To confirm: we'll deliver on
   tomorrow (Thu 24 Dec), evening (4pm–7pm). Is that correct?") and the `OUTCOME_CONFIRMED` event.
   It names the day and the time window, but not the address.
5. What was **written**: `TMS_WRITE_DONE` with the payload and the idempotency key
   `ndr:<ndr_id>:reattempt:v1`, and `REATTEMPT_SCHEDULED` in the TMS's own timeline.

### What I tell the operations head

- **What went wrong:** the bot mistook a question ("where do you deliver?") for a request to deliver
  again, and moved the customer from an address change to a re-attempt at the old address.
- **Impact:** caught in our own testing; nothing wrong was written. In production the same trail would
  show exactly which shipments were affected: re-attempts booked on address-issue NDRs where the
  customer never gave a working address.
- **The fix (done, with regression tests):**
  - questions about coverage ("where do you deliver?", "which areas?", "kahan deliver karte ho?",
    "எங்கெல்லாம் டெலிவரி?") are now their own intent. The bot answers honestly (the TMS checks one
    pincode at a time and has no list) and repeats its question, without touching the draft;
  - after a turned-down pincode, an unclear reply gets "please share the full address", not a pincode
    question about the old street;
  - the customer's exact conversation is a test, together with look-alikes that must not change
    ("where is my delivery?", "deliver tomorrow, same location"). The 300 sample replays and the 60
    held-out ones gave the same replies as before.
- **Found the same day, same area:** a new address was always written with the NDR's city ("..., Delhi,
  near the park, Mumbai - 110033"). The city now comes from the customer's message or the pincode.
  That changed 14 replies in 7 of the 60 held-out test conversations, all from a wrong city to the right one.
- **Next hardening (proposed):** when the failure reason was the address, the re-attempt confirmation
  should repeat the address it will deliver to, so the customer can catch this kind of mistake before "yes".

### How a wrong booking is corrected (process)

- The bot can never book a second outcome for the same NDR. The outbox allows one outcome per NDR, and
  a different request after a booking is a conflict. The customer is told the support team will help,
  and the chat moves to "needs agent".
- An agent cannot re-book it from the console either, for the same reason: the console answers "this
  shipment already has a booked outcome; nothing new was written". A changed outcome after
  write-back is a **human-only path in the TMS**: the desk changes it directly in the TMS. This is on
  purpose: couriers are penalised for double bookings, and an automatic "correction" is a second booking.
- A retry of the same request sends the same idempotency key, so the TMS replays the first answer instead
  of booking twice. That is how a lost acknowledgement still gives exactly one re-attempt (tested with
  faults, and in the local load test).

## 2. Scope: what five days went into

**Prioritised:**

1. **Correct write-back, exactly once.** Outbox, fixed idempotency keys, a read-back when every retry fails,
   the 30-requests-per-minute budget with room kept for writes, background retries with the same key.
   Tested with lost acknowledgements, 500s, 429s and timeouts, and under load (`docs/LOADTEST.md`).
2. **Safety.** Replies only from fixed templates (no refunds, discounts or free delivery can be
   promised), STOP honoured in every state, phone numbers encrypted and masked in logs, nothing
   written on silence.
3. **The evaluation.** The two eval endpoints with the exact names; 300/300 on the sample conversations
   and 85% on the first blind run of 60 held-out ones (`docs/TESTING.md`).
4. **The ops console**, so the desk sees everything and can take over, and brand rules (G2).

**Left out, and why:**

- **Real WhatsApp or SMS.** The brief accepts a WhatsApp-style web chat; a real provider needs business
  verification and approved templates.
- **The outbound voice call** (stretch bonus). Time went to exactly-once writes and the console.
- **Changing an outcome after write-back** (human-only path, above).
- **The Claude fallback is off on the deploy.** The budget is zero, and the rules cover all 300 samples;
  the fallback is built, masked (no phone numbers or addresses leave the app) and can be switched on.
- **More than one app process.** The live change feed and the scheduler run in one process; scaling
  out needs Postgres notifications or Redis.
- **Known gaps:** the Hindi and Tamil wording of the newest templates needs a native speaker's read, and
  a new address in a city with an unknown pincode prefix still takes the NDR's city.

## 3. Rollout: the first week

Start with one or two pilot brands and keep a control group (the desk's current process) for comparison.

| Metric | How it is measured | Target or guard rail |
|---|---|---|
| Contact rate within 30 min | Console metric: first bot message minus the failed attempt | The client's headline ask: every NDR within 30 min |
| Reply rate, by language | Customers who answered at least once | Find languages where the opener does not land |
| Saved rate, by reason code | Outcome booked: re-attempt, address or prepaid | Where the rescue works and where it does not |
| Re-attempt success | **Actual deliveries** from later TMS delivery events. A booked slot only proves a re-attempt was scheduled (brief, p5) | Above 70% within 4 weeks |
| RTO rate vs the control group | Pilot brands against the control | From 31% to below 24% within 4 weeks |
| Median time to resolve | Console metric | Under 2 hours |
| Handoff and takeover rate | "Needs agent", "with agent", "no reply" queues | Read every handoff daily in week 1: each one is a missed intent or a real edge case |
| Opt-out rate | STOP per conversation | Watch for openers that annoy |
| Duplicate writes | Shipments with more than one outcome event in the TMS | **Must be 0** |
| TMS errors and 429s | Per hour, from the app's TMS call log | 429s caused by us must stay at 0 |
| ₹ per rescued shipment | LLM cost per saved shipment (console) | ₹0 rules-only; about ₹4–6 if the fallback is on |
| Wrong reschedules | Re-attempts on address-issue NDRs without a working address step (the audit from the role-play) | Reviewed weekly |
