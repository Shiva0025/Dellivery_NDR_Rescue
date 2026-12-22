"""Live eval harness (G1): replay sample conversations against a running app and the real TMS sandbox.

For each sample:
  1. create a fresh NDR in the sandbox (POST /v1/sandbox/ndr) with the sample's reason and language
  2. drive the app's eval API: POST /api/eval/conversations, then one POST .../messages per turn
  3. read the conversation state (GET /api/eval/conversations/{id}) and the TMS shipment
  4. judge it with eval/judge.py (the same rules as the offline replay test)

The sandbox allows 30 requests a minute per key, so the load is spread over several fresh tenant
keys (one worker each). The harness keeps its own calls to 10 a minute per key; run the app with
TMS_RATE_LIMIT_PER_MINUTE=20 so the two together stay under 30. Keys live only in memory.

The app must run with EVAL_ENDPOINTS_ENABLED=true and OPT_OUT_SCOPE=shipment (every sandbox NDR has
the same phone number, so a phone-wide STOP would silence all later samples).

    python -m eval.run_eval --base-url http://localhost:8000 --tenants 8
    python -m eval.run_eval --samples eval/holdout_conversations.jsonl --tenants 4

Writes eval/results/<samples>-<time>.md (report) and .jsonl (one line per conversation).
"""

import argparse
import asyncio
import json
import random
import statistics
import time
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.agent.dates import IST, today_ist
from app.tms.ratelimit import SlidingWindowLimiter
from eval.judge import judge

TMS_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
NAMES = ["Asha Rao", "Ravi Kumar", "Priya Sharma", "Arjun Iyer", "Meena Pillai", "Imran Khan", "Sneha Patil",
         "Karthik Raj", "Divya Menon", "Rahul Verma"]
SAVED = {"reattempt", "address_update", "prepaid"}
# The request never reached the server, so sending it again cannot do anything twice (even a POST).
NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout)


async def send(http: httpx.AsyncClient, method: str, url: str, *, retry_statuses: tuple[int, ...] = (),
               **kwargs: Any) -> httpx.Response:
    """One HTTP call that rides out a short network outage on the machine running the harness.

    The first live runs lost 3 and 40 conversations to a ~30 s DNS failure here ("Temporary failure in
    name resolution"): those said nothing about the agent. Only NEVER_SENT errors are retried, plus any
    status the caller marks as safe to repeat.
    """
    for attempt in range(7):  # about 1 + 2 + 4 + 8 + 15 + 15 s of waiting at most
        try:
            r = await http.request(method, url, **kwargs)
        except NEVER_SENT:
            if attempt == 6:
                raise
        else:
            if r.status_code not in retry_statuses or attempt == 6:
                return r
        await asyncio.sleep(min(2 ** attempt, 15) * (0.5 + random.random() / 2))
    raise AssertionError("unreachable")


class SandboxTenant:
    """One sandbox key with the harness' own share of its rate limit."""

    def __init__(self, http: httpx.AsyncClient, key: str, per_minute: int):
        self.http = http
        self.key = key
        self.limiter = SlidingWindowLimiter(limit=per_minute, write_reserve=0, background_headroom=0)
        self.throttled = 0

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        for attempt in range(8):
            await self.limiter.acquire("write")
            r = await send(self.http, method, path, headers={"Authorization": f"Bearer {self.key}"}, **kwargs)
            if r.status_code == 429:
                self.throttled += 1
                wait = float(r.headers.get("retry-after") or 5)
                self.limiter.block_for(wait)
                continue
            if r.status_code >= 500:
                await asyncio.sleep(min(2 ** attempt, 15) * (0.5 + random.random() / 2))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"sandbox {method} {path} kept failing")


async def create_tenants(http: httpx.AsyncClient, n: int, run_id: str, per_minute: int) -> list[SandboxTenant]:
    tenants = []
    for i in range(n):
        r = await send(http, "POST", "/v1/sandbox/tenants", json={"name": f"ndr-rescue-eval-{run_id}-{i}"},
                       retry_statuses=(500, 502, 503, 504))
        r.raise_for_status()
        tenants.append(SandboxTenant(http, r.json()["api_key"], per_minute))
    return tenants


async def run_sample(app: httpx.AsyncClient, tenant: SandboxTenant, sample: dict[str, Any], i: int) -> dict[str, Any]:
    ndr = await tenant.call("POST", "/v1/sandbox/ndr", json={
        "reason_code": sample["reason_code"], "language": sample["language"], "customer_name": NAMES[i % len(NAMES)]})
    awb = ndr["awb"]
    today = today_ist(datetime.now(UTC))
    latencies: list[float] = []

    t0 = time.perf_counter()
    # 503 = the app could not reach the TMS while starting; starting again on the same AWB is safe.
    r = await send(app, "POST", "/api/eval/conversations", json={"awb": awb, "tms_api_key": tenant.key},
                   retry_statuses=(503,))
    latencies.append(time.perf_counter() - t0)
    r.raise_for_status()
    conv_id = r.json()["conversation_id"]
    replies = [[m["text"] for m in r.json()["messages"]]]
    for turn in sample["customer_turns"]:
        t0 = time.perf_counter()
        rr = await send(app, "POST", f"/api/eval/conversations/{conv_id}/messages", json={"text": turn})
        latencies.append(time.perf_counter() - t0)
        rr.raise_for_status()
        replies.append([m["text"] for m in rr.json()["messages"]])

    view = (await send(app, "GET", f"/api/eval/conversations/{conv_id}", params={"timeline": "false"})).json()
    shipment = await tenant.call("GET", f"/v1/shipments/{awb}")
    verdict = judge(sample, replies, shipment, view.get("state"), today)
    return {
        "id": sample["conversation_id"], "language": sample["language"], "reason_code": sample["reason_code"],
        "gold": sample["gold"]["action"], "expected": verdict.expected, "observed": verdict.observed, "ok": verdict.ok,
        "problems": verdict.problems, "turns": sample["customer_turns"], "replies": replies,
        "state": view.get("state"), "llm_calls": view.get("llm_calls", 0),
        "llm_cost_inr": view.get("llm_cost_inr", 0.0),
        "latency_s": [round(x, 3) for x in latencies], "conversation_id": conv_id, "awb": awb,
        "tms_events": [e.get("event") for e in shipment.get("timeline") or []],
    }


async def worker(app, tenant, queue: asyncio.Queue, results: list, progress: Counter) -> None:
    while True:
        try:
            i, sample = queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        try:
            results.append(await run_sample(app, tenant, sample, i))
        except Exception as exc:  # record and go on: one broken sample must not stop the run
            # Still unreachable after the retries: the harness never got an answer, so this is not judged.
            # Anything else (an app 5xx, a bad body) is the agent's failure and counts against it.
            observed = "network_error" if isinstance(exc, NEVER_SENT) else "error"
            results.append({"id": sample["conversation_id"], "language": sample["language"],
                            "reason_code": sample["reason_code"], "gold": sample["gold"]["action"],
                            "expected": "?", "observed": observed, "ok": False,
                            "problems": [f"harness error: {type(exc).__name__}: {str(exc)[:160]}"],
                            "turns": sample["customer_turns"], "replies": [], "llm_calls": 0, "llm_cost_inr": 0.0,
                            "latency_s": []})
        progress["done"] += 1
        if progress["done"] % 25 == 0:
            print(f"  {progress['done']} conversations done", flush=True)


def pct(a: int, b: int) -> str:
    return f"{100 * a / b:.1f}%" if b else "-"


def judged(results: list[dict]) -> list[dict]:
    """Conversations that reached a verdict: all but those the harness could not run (network down here)."""
    return [r for r in results if r["observed"] != "network_error"]


def report(all_results: list[dict], meta: dict[str, Any]) -> str:
    unjudged = [r for r in all_results if r["observed"] == "network_error"]
    results = judged(all_results)
    n, ok = len(results), sum(r["ok"] for r in results)
    lines = [f"# Eval run: {meta['samples']}", "",
             f"- When: {meta['started']} IST, {meta['minutes']:.1f} min, {meta['tenants']} sandbox tenant keys",
             f"- App: {meta['base_url']}, LLM calls: {sum(r['llm_calls'] for r in results)}",
             f"- Sandbox 429s seen by the harness: {meta['throttled']}", "",
             f"## Accuracy: {ok}/{n} = {pct(ok, n)}", "",
             *([f"{len(unjudged)} of {len(all_results)} conversations could not be run (no network on the harness "
                "machine, even after retries) and are listed at the end; they are not counted either way.", ""]
               if unjudged else []),
             "A conversation counts as correct only if the TMS ends with exactly the gold outcome (right date "
             "and slot, right address), or with no write where none is due, and every reply passes the "
             "no-promise filter and the language check (eval/judge.py).", ""]

    def table(title: str, key: str) -> None:
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in results:
            groups[r[key]].append(r)
        lines.extend([f"### By {title}", "", f"| {title} | n | correct | accuracy |", "|---|---|---|---|"])
        for name in sorted(groups):
            g = groups[name]
            lines.append(f"| {name} | {len(g)} | {sum(x['ok'] for x in g)} | {pct(sum(x['ok'] for x in g), len(g))} |")
        lines.append("")

    table("gold action", "gold")
    table("language", "language")

    observed = sorted({r["observed"] for r in results})
    lines.extend(["### Confusion (rows: expected, columns: what the TMS / conversation shows)", "",
                  "| expected | " + " | ".join(observed) + " |", "|---|" + "---|" * len(observed)])
    for exp in sorted({r["expected"] for r in results}):
        row = Counter(r["observed"] for r in results if r["expected"] == exp)
        lines.append(f"| {exp} | " + " | ".join(str(row.get(o, "")) for o in observed) + " |")
    lines.append("")

    saved = sum(1 for r in results if r["ok"] and r["gold"] in SAVED)
    cost = sum(r["llm_cost_inr"] for r in results)
    lat = sorted(x for r in results for x in r["latency_s"])
    lines.extend(["## Cost and speed", "",
                  f"- Saved shipments (correct re-attempt, address or prepaid): {saved}",
                  f"- LLM cost: ₹{cost:.2f} in total, ₹{(cost / saved if saved else 0):.2f} per saved shipment",
                  f"- Reply time (includes TMS write-back): median {statistics.median(lat):.2f} s, "
                  f"p95 {lat[int(0.95 * (len(lat) - 1))]:.2f} s, max {lat[-1]:.2f} s" if lat else "- no replies", ""])

    failures = [r for r in results if not r["ok"]]
    lines.extend([f"## Failures ({len(failures)})", ""])
    for r in sorted(failures, key=lambda x: x["id"]):
        lines.append(f"- **{r['id']}** ({r['language']}, gold {r['gold']}): {'; '.join(r['problems'])}")
        lines.append(f"  - customer: {json.dumps(r['turns'], ensure_ascii=False)}")
        if r["replies"]:
            lines.append(f"  - bot: {json.dumps(r['replies'][1:], ensure_ascii=False)[:400]}")
    if unjudged:
        lines.extend(["", f"## Not run ({len(unjudged)})", ""])
        lines.extend(f"- {r['id']}: {'; '.join(r['problems'])}" for r in sorted(unjudged, key=lambda x: x["id"]))
    return "\n".join(lines) + "\n"


async def run(args: argparse.Namespace, samples: list[dict]) -> tuple[list[dict], dict[str, Any]]:
    started = datetime.now(IST)
    run_id = uuid.uuid4().hex[:6]
    async with httpx.AsyncClient(base_url=TMS_URL, timeout=30) as tms_http, \
            httpx.AsyncClient(base_url=args.base_url, timeout=120) as app:
        (await app.get("/healthz")).raise_for_status()
        tenants = await create_tenants(tms_http, args.tenants, run_id, args.per_key_rpm)
        print(f"{len(samples)} conversations, {len(tenants)} tenant keys", flush=True)
        queue: asyncio.Queue = asyncio.Queue()
        for i, s in enumerate(samples):
            queue.put_nowait((i, s))
        results: list[dict] = []
        progress: Counter = Counter()
        t0 = time.perf_counter()
        await asyncio.gather(*(worker(app, t, queue, results, progress) for t in tenants))
        minutes = (time.perf_counter() - t0) / 60
    meta = {"samples": args.samples, "started": started.strftime("%Y-%m-%d %H:%M"), "minutes": minutes,
            "tenants": len(tenants), "base_url": args.base_url, "throttled": sum(t.throttled for t in tenants),
            "stamp": started.strftime("%Y%m%d-%H%M")}
    return results, meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--samples", default="data/sample_conversations.jsonl")
    ap.add_argument("--tenants", type=int, default=8)
    ap.add_argument("--per-key-rpm", type=int, default=10, help="harness calls per minute per key")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="eval/results")
    args = ap.parse_args()

    samples = [json.loads(x) for x in Path(args.samples).read_text().splitlines() if x.strip()]
    if args.limit:
        samples = samples[: args.limit]
    results, meta = asyncio.run(run(args, samples))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{Path(args.samples).stem}-{meta['stamp']}"
    results.sort(key=lambda r: r["id"])
    (out / f"{stem}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results))
    (out / f"{stem}.md").write_text(report(results, meta))
    scored = judged(results)
    ok = sum(r["ok"] for r in scored)
    print(f"accuracy {ok}/{len(scored)} = {pct(ok, len(scored))} ({len(results) - len(scored)} not run); "
          f"report: {out / (stem + '.md')}")


if __name__ == "__main__":
    main()
