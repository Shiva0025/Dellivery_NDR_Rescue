# Local load test

Many customers at once, end to end, with the TMS failing the way the sandbox does. Everything runs on
one laptop: no Neon, no Render, no real TMS sandbox ("do not break it").

```bash
python -m loadtest.run                      # all three scenarios, about 5 minutes; needs Docker
python -m loadtest.run --scenario flaky     # one of: healthy, flaky, one-tenant
```

## Setup

| Part | What runs |
|---|---|
| Database | Postgres 16 in Docker (`postgres:16-alpine`), the same engine as Neon. Removed at the end |
| TMS | The fake TMS from the tests (`tests/fake_tms.py`) as a local server (`loadtest/fake_tms_server.py`). It keeps the sandbox's rules (idempotent replays, date window, pincodes) and adds, at random but repeatable (seeded): 100–600 ms per request, **500s**, **429s**, **writes that are applied and then answered 500**, and **writes that are applied and answered only after the client gave up** (4 s, past a 3 s client timeout). Like the sandbox it allows 30 requests per minute per key, and counts every request over it |
| App | `uvicorn app.main:app`, one process, as on Render. The background scheduler runs, because it retries writes parked by a fault |
| Customers | Through the eval API. Each gets a fresh NDR and a full conversation: 7 in 10 re-attempts (opener, "tomorrow evening", "yes"), 2 in 10 address changes (a new address with a served pincode, "yes"), 1 in 10 returns ("I don't want it, return it", "yes") |

After the load it waits for parked writes to land, then checks every shipment in the fake TMS: exactly
one outcome event, of the right kind.

## Scenarios

| Scenario | Customers | At a time | TMS keys | TMS behaviour |
|---|---|---|---|---|
| healthy | 300 | 50 | 50 | 100–600 ms latency, no faults |
| flaky | 300 | 50 | 50 | latency, 10% 500s, 3% 429s, 5% of writes applied then 500, 3% of writes applied then too slow |
| one-tenant | 30 | 30 | 1 | the same faults, with everyone sharing one key's 30 requests a minute |

## Results

Run on 2026-12-23 13:57 IST, on a 12-core laptop (x86_64). These are laptop numbers, not
Render capacity: Render's free plan has a fraction of one CPU. What carries over is the correctness, and
the shape of the TMS bottleneck.

| Scenario | Time | Conversations a minute | App 5xx | Exactly one TMS write | Double bookings | Requests over the TMS limit | Start p50 / p95 / max (s) | Message p50 / p95 / max (s) | "yes" p50 / p95 / max (s) | App peak memory |
|---|---|---|---|---|---|---|---|---|---|---|
| healthy | 14 s | 1273 | 0 | **300/300** | **0** | **0** | 1.0 / 1.6 / 1.7 | 0.3 / 0.8 / 1.1 | 0.7 / 1.0 / 1.3 | 213 MB |
| flaky | 68 s | 266 | 0 | **300/300** | **0** | **0** | 1.0 / 2.7 / 56.3 | 0.1 / 0.8 / 51.5 | 0.6 / 3.6 / 7.1 | 215 MB |
| one-tenant | 189 s | 10 | 0 | **30/30** | **0** | **0** | 124.3 / 186.6 / 186.7 | 0.1 / 62.0 / 123.6 | 1.3 / 62.3 / 62.9 | 189 MB |

Faults injected in the flaky run: 115 500s, 40 429s, 22 writes applied and then answered 500, and 14
writes applied and answered too late. 36 retries reached the TMS with the same idempotency key and were
answered from the first booking: none was booked twice. In the one-tenant run: 8 500s, 6 429s,
2 writes applied then answered 500, 2 replays.

### What the numbers say

- **Correctness held under every scenario:** every shipment got exactly one outcome of the right kind,
  every conversation ended resolved, and no request went over the TMS limit.
- **The app is not the bottleneck.** With many keys it handled about 1,270 full conversations a minute
  on a laptop, at about 210 MB of memory (Render's free plan allows 512 MB).
- **The TMS limit is.** With one key, 30 requests a minute allow about 9–10 full conversations a minute
  (each start reads the NDR and the shipment's opt-out flag; reads get 25 of the 30 slots, 5 are kept
  for bookings). When 30 customers arrive at once on one key, the median opener waits about 2 minutes and
  the last about 3. The app returned no errors; it queues, but a caller with a 30–60 s HTTP timeout would
  give up first. Production web chat shares the deployment's one key, but its openers come from
  the poller, which reads 50 NDRs per request.
- **The slowest requests in the flaky run (about 55 s)** were customers whose key had used its minute on
  retries after injected faults: the app waited for a slot instead of going over the limit.

## What the first run found (all fixed)

| Problem | First run | Fix | After |
|---|---|---|---|
| Conversations started at the same moment with a new TMS key all inserted the same tenant row | some starts failed with a 500, and the first healthy run stopped early | Insert the row if absent (`ON CONFLICT DO NOTHING`); the others read it | 0 errors |
| Database connections held while waiting up to a minute for a TMS slot | one-tenant: 7 of 30 customers got a 500 (pool of 5 + 10 ran out after 30 s) | The opt-out read happens before the database session; Postgres pool 10 + 20, 60 s timeout | 30 of 30 booked, 0 errors |
| Our limiter reused a slot exactly 60 s later; the TMS counts on arrival | 4 requests over the limit | 2 s margin on the window | 0 over the limit |

A server can only count a request when it arrives, so the margin matters on the real sandbox too.

The tenant race and the limiter margin have regression tests (`tests/test_coverage_and_addresses.py`). The pool
fix has no unit test; it is shown by the one-tenant rerun above (7 errors before, 0 after). A test also
checks that an opt-out known only to the TMS still silences a new conversation after the read moved.

## Known limits

- **Verified up to 30 customers at once on one key.** A message turn still holds its database connection
  while it waits for a TMS slot (for example, for a pincode check); the pool is 30. More open chats
  waiting on one key at the same moment could run the pool out. The fix is to make those reads before
  the session opens, as the start of a conversation now does. It was left for after the pilot because
  that path carries the exactly-once booking.
- **Laptop, not Render.** One process on 12 cores; Render's free plan has a fraction of one CPU.

