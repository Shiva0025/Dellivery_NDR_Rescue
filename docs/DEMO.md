# Live demo script

About 15 minutes, on the live site, in an incognito window. The bonus only counts when it is
"demonstrated live" (brief, p4), so every bonus item below is shown on the deployed app, not in tests.

- Live site: https://dellivery-ndr-rescue-n3be.onrender.com
- Ops console: `/console`. Ops head `lead@ndr.demo` / `lead-demo-2026`, agent `agent@ndr.demo` / `agent-demo-2026`
- Use **one** login per browser. Every tab shares one login cookie. For the agent and the ops head at the
  same time, use one normal and one private window. (A tab now notices when another tab logs in as
  someone else and switches to that user.)

## 0. Before the call

1. Open `/livez` once. It answers in under a second when the app is warm. The app pings itself every
   5 minutes so Render's free plan does not put it to sleep.
2. Log in as the ops head, open **Brand rules** and check that every brand says **defaults**. Evaluators
   use this site, so nothing may be left switched off.
3. Click **Seed demo NDRs** twice. Each click creates 6 fresh NDRs in the TMS sandbox and contacts them
   at once. Seeds cycle through the five reason codes, and the language moves on every 5 NDRs
   (English → Hinglish → Hindi → Tamil). Click again until the language filter shows Hindi and Tamil
   rows. The header shows "last seed: N created, N contacted".

## 1. The opener and the 30-minute target (M3, M5)

- Pick any new row. The first message names the brand, the item and **why** delivery failed (one opener
  per reason code), in the customer's language and script.
- The metrics strip shows "Contacted" and "% within 30 min": seeded NDRs are contacted within seconds.
- Why "% within 30 min" is below 100% (72.8% on 26 Dec: 59 of 81 NDRs): it counts from the courier's failed
  attempt time in the TMS (`attempted_at`), not from when the app first saw the NDR. All 22 late NDRs came in
  one batch. The sandbox tenant the live app now uses had been generating NDRs since 04:14 UTC on 23 Dec, and
  its key was set on Render at about 06:10 UTC. The first poll with that key (06:12 UTC) picked up the 30
  NDRs waiting in it at once; 22 of them were already more than 30 minutes old. The other 51 NDRs were all
  contacted within 30 minutes. The metric stays strict on purpose: it is the client's 30-minute target,
  measured from the failure.

## 2. Address change with the pincode coverage check (M3 + bonus)

Open an **Address issue** row, then **Open customer chat ↗**. Send:

| Customer types | Bot does |
|---|---|
| `26/C, Electronics City Phase 1, Hosur Road, Bengaluru 560100, opposite Infosys Gate 10` | Asks the TMS about 560100 (`GET /v1/pincodes/560100`): valid but **not served**, so it says so and asks for another address or a return |
| `where do you deliver?` | The TMS can only check one pincode at a time and has no list, so the bot says it cannot list areas but checks any full address. It does **not** start a re-attempt |
| `Flat 12, 3rd Cross, MG Road, Bengaluru 560038, near Metro station` | 560038 is served. It confirms the new address **with Bengaluru as the city**, even if the NDR was for another city |
| `yes` | Writes the address to the TMS once and confirms |

Other refused pincodes on the sandbox: 400001, 600001, 110001. Served: 560038, 110033. A 5-digit pincode
(`56003`) is caught before any TMS call.

In the console, the timeline for that shipment shows `PINCODE_REJECTED`, `OUTCOME_CONFIRMED` and
`TMS_WRITE_DONE` next to the TMS's own timeline, and the outbox row shows the idempotency key
`ndr:<ndr_id>:address:v1`.

## 3. Tamil and Hindi script, through to a booking (M3 + bonus)

- A **Tamil** row: send `நாளை மாலை` ("tomorrow evening"). The bot confirms the day and the time window in
  Tamil script. Send `சரி` ("OK"): the re-attempt is booked.
- A **Hindi** row: send `कल शाम को भेज दो`, then `हाँ`.
- Hinglish works too: `kal shaam bhej do`, then `haan`.
- The dates are in IST, from today to 3 days ahead, and never a Sunday. Ask for Sunday and the bot offers
  the open days.
  On a Saturday, "tomorrow evening" (or `நாளை மாலை`, `कल शाम`) gets "we don't deliver on Sundays" and Monday
  evening is proposed in the same message; the yes books Monday.

## 4. STOP (M6)

In any open chat, send `STOP` (or `band karo`, `बंद करो`, `நிறுத்து`). The bot confirms once and calls the
TMS opt-out. Any later message gets no reply. The row moves to **Opted out**. STOP is not a refusal: no
return is booked.

## 5. No reply: one reminder, then ops (M3)

Open a fresh chat and say nothing. After 2 minutes (`REMINDER_AFTER_MINUTES=2` on the demo deploy;
120 in production) the bot sends **one** reminder. After 2 more minutes the chat goes to ops with the
reason "no reply". Nothing is written to the TMS on silence. The row is in the **No reply** queue.

## 6. Takeover, agent reply, manual outcome, release (M5)

1. Open a conversation and click **Take over**. The bot stops answering that customer.
2. Type a reply as the agent. The same no-promise filter warns about refunds, discounts or free delivery.
3. Book an outcome by hand (for example a re-attempt). It goes through the same outbox and idempotency
   key as the bot, so a double click books nothing twice.
4. Click **Release to bot**. The bot takes over again from where the dialogue was.

## 7. Brand rules (G2)

1. **Brand rules** → pick a brand → untick **Return (RTO)** → Save.
2. Open a chat for that brand with the reason "Refused". The opener no longer mentions a return, in any
   language. Send `please return the order`: nothing is written, and the chat goes to **Needs agent**.
3. **Reset to defaults** straight away.

Conversations opened through the eval API always use the defaults, so step 7 cannot change an
evaluator's run.

## 8. The eval endpoints (by curl)

Replace `<sandbox tenant key>` with your own key from `POST /v1/sandbox/tenants` on the sandbox, and
`<awb>` with an open NDR of that tenant.

```bash
BASE=https://dellivery-ndr-rescue-n3be.onrender.com
curl -s -X POST $BASE/api/eval/conversations -H 'Content-Type: application/json' \
  -d '{"awb": "<awb>", "tms_api_key": "<sandbox tenant key>"}'
# -> {"conversation_id": "...", "messages": [{"text": "Hi ..., this is ... delivery support. ..."}]}
curl -s -X POST $BASE/api/eval/conversations/<conversation_id>/messages -H 'Content-Type: application/json' \
  -d '{"text": "tomorrow evening"}'
curl -s -X POST $BASE/api/eval/conversations/<conversation_id>/messages -H 'Content-Type: application/json' \
  -d '{"text": "yes"}'
# the reply comes only after the TMS write: exactly one REATTEMPT_SCHEDULED on the shipment
```

## What is shown from the repo, not live

- Exactly-once under failure (lost acknowledgements, 500s, 429s, timeouts): `pytest -q` and the local
  load test (`docs/LOADTEST.md`). These faults cannot be triggered on demand on the real sandbox.
- Accuracy on the 300 sample conversations: `eval/run_eval.py` (results in `docs/TESTING.md`).
