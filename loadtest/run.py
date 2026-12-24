# ruff: noqa: ASYNC210, ASYNC220, ASYNC221, ASYNC230  (a command-line orchestrator: blocking setup is fine)
"""Local load test: many customers at once, through the eval API, against a fake TMS. No Neon, no Render,
no real sandbox. Everything runs on this machine:

  Postgres 16 in Docker (container ndr-load-pg, removed at the end)
  the fake TMS as a server (loadtest/fake_tms_server.py), with the sandbox's faults and its 30 rpm limit
  the app with uvicorn, one process, as on Render

Each customer gets a fresh NDR and one of three conversations, through to a booking:
  re-attempt (7 in 10): opener, "tomorrow evening", "yes"
  address (2 in 10):    opener, a new address with a served pincode, "yes"
  return (1 in 10):     opener, "I don't want it, return it", "yes"

Then it waits for any write parked by a fault to land, and checks: every shipment has exactly one write
in the TMS, no conversation is left unresolved, no request over the TMS rate limit, no 5xx from the app.

    python -m loadtest.run                       # all three scenarios
    python -m loadtest.run --scenario flaky      # one of: healthy, flaky, one-tenant
"""

import argparse
import asyncio
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

APP_PORT, TMS_PORT, PG_PORT = 18700, 18701, 55432
APP, TMS = f"http://127.0.0.1:{APP_PORT}", f"http://127.0.0.1:{TMS_PORT}"
CONTAINER = "ndr-load-pg"
PG_PASSWORD = "ndr-load-local-only"  # a throwaway local container, never reachable from outside
IST = timezone(timedelta(hours=5, minutes=30))
SANDBOX_FAULTS = {"LOAD_FAULT_500": "0.10", "LOAD_FAULT_429": "0.03", "LOAD_FAULT_COMMIT_500": "0.05",
                  "LOAD_FAULT_SLOW_ACK": "0.03", "LOAD_LATENCY_MS": "100,600"}
SCENARIOS = {
    # name: (customers, concurrency, tenant keys, fake TMS settings)
    "healthy": (300, 50, 50, {"LOAD_LATENCY_MS": "100,600"}),
    "flaky": (300, 50, 50, SANDBOX_FAULTS),
    "one-tenant": (30, 30, 1, SANDBOX_FAULTS),
}
ADDRESS = "Flat 12, 3rd Cross, MG Road, near Metro station, 560038"


def day_phrase() -> str:
    tomorrow = datetime.now(IST).date() + timedelta(days=1)
    return "day after tomorrow evening" if tomorrow.weekday() == 6 else "tomorrow evening"  # no Sundays


def flow_for(i: int) -> tuple[str, str, list[str], str]:
    """(flow, reason code, customer turns, expected TMS event) for customer i."""
    if i % 10 in (7, 8):
        return "address", "ADDRESS_ISSUE", [ADDRESS, "yes"], "ADDRESS_UPDATED"
    if i % 10 == 9:
        return "return", "CUSTOMER_REFUSED", ["I don't want it, return it", "yes"], "RTO_CONFIRMED"
    return "re-attempt", "CUSTOMER_NOT_REACHABLE", [day_phrase(), "yes"], "REATTEMPT_SCHEDULED"


def sh(*cmd: str, check: bool = True) -> str:
    return subprocess.run(cmd, check=check, capture_output=True, text=True).stdout.strip()


def psql(db: str, sql: str) -> list[list[str]]:
    out = sh("docker", "exec", CONTAINER, "psql", "-U", "postgres", "-d", db, "-tAF", "|", "-c", sql)
    return [line.split("|") for line in out.splitlines() if line]


def start_postgres() -> None:
    sh("docker", "rm", "-f", CONTAINER, check=False)
    sh("docker", "run", "-d", "--rm", "--name", CONTAINER, "-e", f"POSTGRES_PASSWORD={PG_PASSWORD}",
       "-p", f"127.0.0.1:{PG_PORT}:5432", "postgres:16-alpine")
    for _ in range(60):
        ready = ["docker", "exec", CONTAINER, "pg_isready", "-U", "postgres"]
        if subprocess.run(ready, capture_output=True).returncode == 0:
            time.sleep(1)  # the image restarts once after its first init
            if subprocess.run(["docker", "exec", CONTAINER, "pg_isready", "-U", "postgres"],
                              capture_output=True).returncode == 0:
                return
        time.sleep(0.5)
    raise SystemExit("Postgres did not start")


def wait_up(url: str, proc: subprocess.Popen, what: str) -> None:
    for _ in range(80):
        if proc.poll() is not None:
            raise SystemExit(f"{what} exited early; see its log")
        try:
            if httpx.get(url, timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise SystemExit(f"{what} did not start")


class RSSWatch:
    """Samples the app's resident memory once a second (Render's free plan has 512 MB)."""

    def __init__(self, pid: int):
        self.pid, self.peak_mb, self._task = pid, 0.0, None

    async def _run(self) -> None:
        while True:
            try:
                with open(f"/proc/{self.pid}/status") as f:
                    rss = next(int(x.split()[1]) for x in f if x.startswith("VmRSS"))
                self.peak_mb = max(self.peak_mb, rss / 1024)
            except (OSError, StopIteration):
                pass
            await asyncio.sleep(1)

    def __enter__(self):
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self

    def __exit__(self, *exc):
        self._task.cancel()


async def customer(i: int, tenants: int, http: httpx.AsyncClient, gate: asyncio.Semaphore, timings: list,
                   results: list) -> None:
    try:
        await _customer(i, tenants, http, gate, timings, results)
    except httpx.HTTPError as exc:  # a dropped connection is a failed customer, not the end of the run
        flow, _, _, expected = flow_for(i)
        timings.append(("dropped", 0.0, 599))
        results.append({"awb": None, "flow": flow, "expected": expected, "error": type(exc).__name__})


async def _customer(i: int, tenants: int, http: httpx.AsyncClient, gate: asyncio.Semaphore, timings: list,
                    results: list) -> None:
    flow, reason, turns, expected = flow_for(i)
    key = f"tms_load_{i % tenants:03d}"
    awb = (await http.post(f"{TMS}/_load/ndr", json={"reason_code": reason, "language": "en"})).json()["awb"]
    async with gate:
        t0 = time.monotonic()
        r = await http.post(f"{APP}/api/eval/conversations", json={"awb": awb, "tms_api_key": key})
        timings.append(("start", time.monotonic() - t0, r.status_code))
        if r.status_code != 200:
            results.append({"awb": awb, "flow": flow, "expected": expected, "error": r.status_code})
            return
        cid, last = r.json()["conversation_id"], ""
        for n, text in enumerate(turns):
            t0 = time.monotonic()
            r = await http.post(f"{APP}/api/eval/conversations/{cid}/messages", json={"text": text})
            step = "confirm (yes)" if n == len(turns) - 1 else "message"
            timings.append((step, time.monotonic() - t0, r.status_code))
            if r.status_code != 200:
                results.append({"awb": awb, "flow": flow, "expected": expected, "error": r.status_code})
                return
            last = " ".join(m["text"] for m in r.json()["messages"])
        results.append({"awb": awb, "flow": flow, "expected": expected, "last": last})


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


async def run_scenario(name: str, logs: str) -> dict:
    customers, concurrency, tenants, tms_env = SCENARIOS[name]
    db = f"ndr_{name.replace('-', '_')}"
    sh("docker", "exec", CONTAINER, "createdb", "-U", "postgres", db)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("LOAD_", "TMS_", "DATABASE_"))}
    tms_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "loadtest.fake_tms_server:app", "--port", str(TMS_PORT), "--no-access-log"],
        env={**base, **tms_env}, stdout=open(f"{logs}/{name}-tms.log", "w"), stderr=subprocess.STDOUT)
    app_env = {**base,
               "DATABASE_URL": f"postgresql://postgres:{PG_PASSWORD}@127.0.0.1:{PG_PORT}/{db}",
               "TMS_BASE_URL": TMS, "TMS_API_KEY": "tms_load_poller", "TMS_TIMEOUT_SECONDS": "3",
               "EVAL_ENDPOINTS_ENABLED": "true", "LLM_ENABLED": "false", "OPT_OUT_SCOPE": "shipment",
               "APP_ENV": "development", "SESSION_SECRET": "load-test-only", "PII_HASH_SALT": "load-test-only",
               # the poller stays out of the way (these NDRs are opened through the eval API); the scheduler
               # keeps running, because it retries writes parked by a fault
               "POLL_INTERVAL_SECONDS": "86400", "FULL_SWEEP_MINUTES": "100000", "SCHEDULER_INTERVAL_SECONDS": "5",
               "WEBHOOK_REGISTER": "false", "KEEP_WARM_MINUTES": "0"}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=app_env, check=True, capture_output=True)
    app_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(APP_PORT), "--no-access-log"],
        env=app_env, stdout=open(f"{logs}/{name}-app.log", "w"), stderr=subprocess.STDOUT)
    try:
        wait_up(f"{TMS}/_load/stats", tms_proc, "fake TMS")
        wait_up(f"{APP}/livez", app_proc, "app")
        timings: list = []
        results: list = []
        gate = asyncio.Semaphore(concurrency)
        limits = httpx.Limits(max_connections=concurrency + 20, max_keepalive_connections=concurrency + 20)
        t_start = time.monotonic()
        with RSSWatch(app_proc.pid) as rss:
            async with httpx.AsyncClient(timeout=300, limits=limits) as http:
                await asyncio.gather(*(customer(i, tenants, http, gate, timings, results) for i in range(customers)))
            load_seconds = time.monotonic() - t_start
            # A write parked by a fault is retried by the scheduler with the same key: wait for it to land.
            settle_deadline = time.monotonic() + 180
            while time.monotonic() < settle_deadline:
                pending = psql(db, "select count(*) from outbox_writes "
                                   "where status not in ('DONE', 'FAILED_PERMANENT')")
                if pending[0][0] == "0":
                    break
                await asyncio.sleep(3)
        settle_seconds = time.monotonic() - t_start - load_seconds
        tms = httpx.get(f"{TMS}/_load/stats", timeout=30).json()
        states = dict(map(tuple, psql(db, "select state, count(*) from conversations group by 1")))
        outbox = dict(map(tuple, psql(db, "select status, count(*) from outbox_writes group by 1")))
        exact = sum(1 for r in results if tms["writes"].get(r["awb"]) == [r["expected"]])
        wrong = [(r["awb"], r["flow"], tms["writes"].get(r["awb"])) for r in results
                 if tms["writes"].get(r["awb"]) != [r["expected"]]]
        by_step: dict[str, list[float]] = {}
        for step, seconds, _ in timings:
            by_step.setdefault(step, []).append(seconds)
        return {
            "scenario": name, "customers": customers, "concurrency": concurrency, "tenant_keys": tenants,
            "tms_settings": tms_env, "load_seconds": round(load_seconds, 1),
            "settle_seconds": round(settle_seconds, 1),
            "conversations_per_minute": round(customers / load_seconds * 60, 1),
            "requests": len(timings), "app_5xx": sum(1 for _, _, code in timings if code >= 500),
            "app_errors": sum(1 for r in results if "error" in r),
            "latency_seconds": {step: {"p50": round(statistics.median(v), 3), "p95": round(pct(v, 95), 3),
                                       "max": round(max(v), 3)} for step, v in by_step.items()},
            "exactly_one_write": f"{exact}/{customers}", "wrong_writes": wrong[:10],
            "duplicate_writes": sum(1 for r in results if len(tms["writes"].get(r["awb"]) or []) > 1),
            "conversation_states": states, "outbox": outbox, "tms": tms["stats"],
            "app_peak_rss_mb": round(rss.peak_mb, 1),
        }
    finally:
        for proc in (app_proc, tms_proc):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def report(r: dict) -> str:
    lines = [f"### {r['scenario']}: {r['customers']} customers, {r['concurrency']} at a time, "
             f"{r['tenant_keys']} TMS key(s)", "",
             f"- Load: {r['load_seconds']} s ({r['conversations_per_minute']} conversations a minute); "
             f"parked writes landed {r['settle_seconds']} s later",
             f"- App requests: {r['requests']}, 5xx: {r['app_5xx']}, failed customers: {r['app_errors']}",
             f"- Exactly one TMS write per shipment: **{r['exactly_one_write']}**, duplicates: "
             f"**{r['duplicate_writes']}**",
             f"- Requests over the TMS rate limit: **{r['tms'].get('rate_limit_violations', 0)}**",
             f"- Conversations: {r['conversation_states']}; outbox: {r['outbox']}",
             f"- TMS: {r['tms']}",
             f"- App peak memory: {r['app_peak_rss_mb']} MB", "",
             "| Step | p50 (s) | p95 (s) | max (s) |", "|---|---|---|---|"]
    for step, v in r["latency_seconds"].items():
        lines.append(f"| {step} | {v['p50']} | {v['p95']} | {v['max']} |")
    if r["wrong_writes"]:
        lines += ["", f"Shipments without exactly one write (first 10): {r['wrong_writes']}"]
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--scenario", choices=[*SCENARIOS, "all"], default="all")
    parser.add_argument("--out", default="loadtest/results.json")
    args = parser.parse_args()
    if not shutil.which("docker"):
        raise SystemExit("needs Docker for the local Postgres")
    logs = "loadtest/logs"
    os.makedirs(logs, exist_ok=True)
    start_postgres()
    results = []
    try:
        for name in (SCENARIOS if args.scenario == "all" else [args.scenario]):
            print(f"running {name} ...", flush=True)
            r = await run_scenario(name, logs)
            results.append(r)
            print(report(r), "\n", flush=True)
    finally:
        sh("docker", "rm", "-f", CONTAINER, check=False)
    with open(args.out, "w") as f:
        json.dump({"ran_at": datetime.now(IST).isoformat(timespec="seconds"), "machine": os.uname().machine,
                   "cpus": os.cpu_count(), "results": results}, f, indent=2)


if __name__ == "__main__":
    asyncio.run(main())
