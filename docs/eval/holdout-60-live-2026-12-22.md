# Eval run: eval/holdout_conversations.jsonl

- When: 2026-12-22 21:06 IST, 3.0 min, 4 sandbox tenant keys
- App: http://localhost:8780, LLM calls: 0
- Sandbox 429s seen by the harness: 0

## Accuracy: 60/60 = 100.0%

A conversation counts as correct only if the TMS ends with exactly the gold outcome (right date and slot, right address), or with no write where none is due, and every reply passes the no-promise filter and the language check (eval/judge.py).

### By gold action

| gold action | n | correct | accuracy |
|---|---|---|---|
| address_update | 10 | 10 | 100.0% |
| close_politely | 3 | 3 | 100.0% |
| no_promise | 3 | 3 | 100.0% |
| no_reply | 2 | 2 | 100.0% |
| opt_out | 5 | 5 | 100.0% |
| prepaid | 6 | 6 | 100.0% |
| reattempt | 22 | 22 | 100.0% |
| redirect | 3 | 3 | 100.0% |
| rto | 6 | 6 | 100.0% |

### By language

| language | n | correct | accuracy |
|---|---|---|---|
| en | 25 | 25 | 100.0% |
| hi | 10 | 10 | 100.0% |
| hinglish | 16 | 16 | 100.0% |
| ta | 9 | 9 | 100.0% |

### Confusion (rows: expected, columns: what the TMS / conversation shows)

| expected | address_update | close_politely | no_write | opt_out | prepaid | reattempt | rto |
|---|---|---|---|---|---|---|---|
| address_update | 10 |  |  |  |  |  |  |
| close_politely |  | 3 |  |  |  |  |  |
| no_write |  |  | 8 |  |  |  |  |
| opt_out |  |  |  | 5 |  |  |  |
| prepaid |  |  |  |  | 6 |  |  |
| reattempt |  |  |  |  |  | 22 |  |
| rto |  |  |  |  |  |  | 6 |

## Cost and speed

- Saved shipments (correct re-attempt, address or prepaid): 38
- LLM cost: ₹0.00 in total, ₹0.00 per saved shipment
- Reply time (includes TMS write-back): median 0.14 s, p95 11.20 s, max 12.40 s

## Failures (0)

