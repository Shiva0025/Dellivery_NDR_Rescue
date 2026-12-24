"""The fake TMS (tests/fake_tms.py) as a local HTTP server for load tests, with the sandbox's flakiness.

Run by loadtest/run.py; nothing here talks to the real sandbox. Faults are random but seeded (LOAD_SEED),
so a run can be repeated. Shares are fractions of requests:

  LOAD_FAULT_500          answered 500 before anything is applied
  LOAD_FAULT_429          answered 429 with Retry-After: 1
  LOAD_FAULT_COMMIT_500   writes only: applied, then answered 500 (the client cannot tell it landed)
  LOAD_FAULT_SLOW_ACK     writes only: applied, then answered after LOAD_SLOW_ACK_SECONDS, past the
                          client's timeout (the "lost acknowledgement")
  LOAD_LATENCY_MS         "min,max" processing delay added to every request (the sandbox: 100-600 ms)

Like the real sandbox it allows 30 requests per minute per key and answers 429 above that. Those are
counted as `rate_limit_violations`: our client should never cause one. Any key starting "tms_load_" is
accepted, so one run can use many tenants. /_load/* is for the load generator only (no key, no limit).
"""

import asyncio
import os
import random
import time
from collections import defaultdict, deque

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from tests.fake_tms import API_KEY, FakeTMS

LIMIT_PER_MINUTE = 30
fake = FakeTMS(n_ndrs=0)
rng = random.Random(int(os.environ.get("LOAD_SEED", "7")))
share = {name: float(os.environ.get(f"LOAD_FAULT_{name}", "0")) for name in ("500", "429", "COMMIT_500", "SLOW_ACK")}
slow_ack_seconds = float(os.environ.get("LOAD_SLOW_ACK_SECONDS", "4"))
lat_lo, lat_hi = (int(x) for x in os.environ.get("LOAD_LATENCY_MS", "0,0").split(","))

windows: dict[str, deque[float]] = defaultdict(deque)
stats: dict[str, int] = defaultdict(int)
inner = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake.app), base_url="http://fake-tms")
app = FastAPI()


@app.post("/_load/ndr")
async def create_ndr(body: dict) -> dict:
    n = fake.add_ndr(body.get("reason_code") or "CUSTOMER_NOT_REACHABLE", language=body.get("language"))
    return {"awb": n["awb"], "ndr_id": n["ndr_id"]}


@app.get("/_load/stats")
async def load_stats() -> dict:
    writes = {awb: [e["event"] for e in s["timeline"] if e["event"] != "DELIVERY_FAILED"]
              for awb, s in fake.shipments.items()}
    return {"stats": dict(stats), "writes": writes}


def _over_limit(key: str, now: float) -> float | None:
    """Counts the request on arrival. Returns the seconds to wait if it is over 30 per minute."""
    window = windows[key]
    while window and now - window[0] >= 60:
        window.popleft()
    if len(window) >= LIMIT_PER_MINUTE:
        return 60 - (now - window[0])
    window.append(now)
    return None


@app.api_route("/{path:path}", methods=["GET", "POST"])
async def proxy(path: str, request: Request) -> Response:
    key = request.headers.get("authorization", "").removeprefix("Bearer ")
    if not key.startswith("tms_load_") and key != API_KEY:
        return JSONResponse({"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key"}}, 401)
    stats["requests"] += 1
    wait = _over_limit(key, time.monotonic())
    if wait is not None:
        stats["rate_limit_violations"] += 1
        return JSONResponse({"error": {"code": "RATE_LIMITED", "message": "30 requests per minute"}}, 429,
                            headers={"Retry-After": str(max(1, int(wait) + 1))})
    if lat_hi:
        await asyncio.sleep(rng.uniform(lat_lo, lat_hi) / 1000)
    is_write = request.method == "POST" and path.startswith("v1/shipments/")
    roll = rng.random()
    if roll < share["500"]:
        stats["fault_500"] += 1
        return JSONResponse({"error": {"code": "INTERNAL", "message": "flaky"}}, 500)
    roll -= share["500"]
    if roll < share["429"]:
        stats["fault_429"] += 1
        return JSONResponse({"error": {"code": "RATE_LIMITED", "message": "slow down"}}, 429,
                            headers={"Retry-After": "1"})
    roll -= share["429"]
    headers = {k: v for k, v in request.headers.items() if k.lower() in ("idempotency-key", "content-type")}
    headers["authorization"] = f"Bearer {API_KEY}"
    upstream = await inner.request(request.method, "/" + path, params=request.query_params, headers=headers,
                                   content=await request.body())
    if is_write:
        if upstream.headers.get("idempotent-replay") == "true":
            stats["writes_replayed"] += 1  # the same key again: answered from the first result, not applied
        elif upstream.status_code < 400:
            stats["writes_applied"] += 1
        else:
            stats["writes_rejected"] += 1
        if roll < share["COMMIT_500"]:
            stats["fault_commit_then_500"] += 1
            return JSONResponse({"error": {"code": "INTERNAL", "message": "flaky"}}, 500)
        roll -= share["COMMIT_500"]
        if roll < share["SLOW_ACK"]:
            stats["fault_slow_ack"] += 1
            await asyncio.sleep(slow_ack_seconds)
    keep = {k: v for k, v in upstream.headers.items() if k.lower() in ("idempotent-replay", "retry-after")}
    return Response(upstream.content, upstream.status_code, headers=keep, media_type="application/json")
