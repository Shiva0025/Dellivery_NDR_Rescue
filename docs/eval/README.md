# Eval reports

Live runs of `eval/run_eval.py` against the real TMS sandbox, copied here from the git-ignored `eval/results/`.
The app ran as the production Docker image on Postgres 16 on a laptop (hence `localhost`), with the LLM off.

Both reports below ran with `TMS_BURST=6` (rate-limit pacing on), which explains their 9-14 s reply tail.
Pacing is now off by default. The comparison that led to that, on the same image at limit 30:

| `TMS_BURST` | Load | Correct | Median | p95 | Max |
|---|---|---|---|---|---|
| 6 | 10 keys, 100 conversations | 100/100 | 0.14 s | 10.1 s | 11.3 s |
| 0 | 10 keys, 100 conversations | 100/100 | 0.13 s | 0.48 s | 0.76 s |
| 6 | 1 key driven flat out, 20 conversations | 20/20 | 0.12 s | 11.5 s | 18.3 s |
| 0 | 1 key driven flat out, 20 conversations | 20/20 | 0.13 s | 1.1 s | 40.1 s |

- [pilot-300-live-2026-12-22.md](pilot-300-live-2026-12-22.md): the 300 pilot conversations
- [render-live-20-2026-12-22.md](render-live-20-2026-12-22.md): 20 pilot conversations against the **deployed** app (Render free + Neon, `TMS_BURST=0`): 20/20, median reply 0.32 s, p95 0.88 s
- [holdout-60-live-2026-12-22.md](holdout-60-live-2026-12-22.md): the 60 holdout conversations (no longer blind: the first, blind run scored 51/60)
