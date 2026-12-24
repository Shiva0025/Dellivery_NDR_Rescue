"""In-process fake of the Dellivery TMS sandbox, plus a transport that injects faults.

The fake copies the behaviour measured against the real sandbox on 2026-12-21:
- per_page is capped at 50. The response is {data, page, per_page, total, next_page}.
- the same Idempotency-Key replays the first response, with the header `idempotent-replay: true`,
  even when the body differs
- a write with a NEW key is applied again, so a second REATTEMPT_SCHEDULED appears in the timeline
- re-attempt dates must fall between today and today+3 (IST) and not on a Sunday; slots are
  morning, afternoon or evening
- address writes to an unserviceable pincode return 422 NOT_SERVICEABLE. Many valid pincodes are
  unserviceable on the sandbox (seen on 23 Dec: 110001, 560001, 560100, 400001, 600001, 999999; 110033
  and 560038 are served); the fake models 110001 and 999999
- an NDR found by ?awb= is returned even when closed; a re-attempt or an RTO closes it (an address
  or payment-mode change leaves it open, checked 2026-12-22); new NDRs are appended to the feed
- POST /v1/webhooks {"url"} registers a webhook (recorded in `webhooks`, never called)
- a 4xx response is not stored under the idempotency key (the same key works once the body is fixed)

FaultyTransport sits between the client and the fake and simulates the network:
  "500"             -> respond 500 without touching the fake
  "429"             -> respond 429 with Retry-After
  "connect_error"   -> raise httpx.ConnectError (nothing was sent)
  "commit_then_500" -> forward the request (the fake applies it), then respond 500
  "lost_ack"        -> forward the request (the fake applies it), then raise ReadTimeout
"""

import copy
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

IST = timezone(timedelta(hours=5, minutes=30))
API_KEY = "tms_test_key"
UNSERVICEABLE = {"999999", "110001"}


def make_ndr(i: int, reason: str = "CUSTOMER_NOT_REACHABLE", brand: str = "Plum", city: str = "Delhi",
             language: str | None = None, payment_mode: str = "COD") -> dict:
    return {
        "ndr_id": f"NDRTEST{i:05d}",
        "awb": f"DLVTEST{100000 + i}",
        "status": "open",
        "brand": brand,
        "reason_code": reason,
        "courier_remark": "Phone switched off, no answer at door",
        "attempt_no": 1,
        "attempted_at": "2026-12-21T03:30:00.000Z",
        "payment_mode": payment_mode,
        "cod_amount": 499,
        "customer": {"name": "Test Customer", "phone": "9000000000", "preferred_language": language},
        "address": {"line1": "1, Test Street", "city": city, "pincode": "110033"},
        "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}],
    }


class FakeTMS:
    def __init__(self, n_ndrs: int = 120, today: date | None = None):
        self.today = today or datetime.now(IST).date()
        self.ndrs = [make_ndr(i) for i in range(1, n_ndrs + 1)]
        self.shipments: dict[str, dict] = {}
        for n in self.ndrs:
            self._add_shipment(n)
        self.idem: dict[str, tuple[int, dict]] = {}
        self.request_log: list[tuple[str, str]] = []
        self.webhooks: list[str] = []
        self.app = self._build_app()

    def _add_shipment(self, n: dict) -> None:
        self.shipments[n["awb"]] = {
            "awb": n["awb"], "brand": n["brand"], "status": "NDR", "payment_mode": n["payment_mode"],
            "cod_amount": n["cod_amount"], "address": dict(n["address"]), "next_attempt": None,
            "opted_out": False, "payment_link": None,
            "timeline": [{"at": n["attempted_at"], "event": "DELIVERY_FAILED", "detail": n["reason_code"]}],
        }

    # helpers used by tests
    def add_ndr(self, reason: str = "CUSTOMER_NOT_REACHABLE", **kwargs) -> dict:
        n = make_ndr(len(self.ndrs) + 1, reason, **kwargs)
        self.ndrs.append(n)
        self._add_shipment(n)
        return n

    def close_ndr(self, awb: str) -> None:
        for n in self.ndrs:
            if n["awb"] == awb:
                n["status"] = "closed"

    def writes(self, awb: str) -> list[dict]:
        """Every outcome-changing event the TMS recorded for this AWB (the first one is the failed attempt)."""
        return [e for e in self.shipments[awb]["timeline"] if e["event"] != "DELIVERY_FAILED"]

    def timeline_events(self, awb: str, event: str) -> list[dict]:
        return [e for e in self.shipments[awb]["timeline"] if e["event"] == event]

    def _view(self, awb: str) -> dict:
        s = self.shipments[awb]
        return {k: copy.deepcopy(s[k]) for k in
                ("awb", "status", "next_attempt", "address", "payment_mode", "payment_link", "opted_out")}

    def _build_app(self) -> FastAPI:
        app = FastAPI()
        fake = self

        @app.middleware("http")
        async def auth(request: Request, call_next):
            fake.request_log.append((request.method, request.url.path))
            if request.headers.get("authorization") != f"Bearer {API_KEY}":
                return JSONResponse({"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key"}}, 401)
            return await call_next(request)

        def err(status: int, code: str, message: str) -> JSONResponse:
            return JSONResponse({"error": {"code": code, "message": message}}, status)

        def idempotent(key: str | None, apply):
            if key and key in fake.idem:
                status, body = fake.idem[key]
                return JSONResponse(body, status, headers={"idempotent-replay": "true"})
            status, body = apply()
            if key and status < 400:
                fake.idem[key] = (status, body)
            return JSONResponse(body, status)

        @app.get("/v1/ndr")
        async def list_ndr(status: str = "open", page: int = 1, per_page: int = 50, awb: str | None = None):
            if awb is not None:
                rows = [n for n in fake.ndrs if n["awb"] == awb]  # any status, like the sandbox
            else:
                rows = [n for n in fake.ndrs if n.get("status", "open") == status]
            per_page = max(1, min(per_page, 50))
            start = (page - 1) * per_page
            chunk = rows[start:start + per_page]
            next_page = page + 1 if start + per_page < len(rows) else None
            return {"data": chunk, "page": page, "per_page": per_page, "total": len(rows), "next_page": next_page}

        @app.get("/v1/shipments/{awb}")
        async def shipment(awb: str):
            if awb not in fake.shipments:
                return err(404, "NOT_FOUND", "unknown awb")
            return fake.shipments[awb]

        @app.get("/v1/pincodes/{pin}")
        async def pincode(pin: str):
            valid = len(pin) == 6 and pin.isdigit() and pin[0] != "0"
            return {"pincode": pin, "valid": valid, "serviceable": valid and pin not in UNSERVICEABLE}

        @app.post("/v1/shipments/{awb}/reattempt")
        async def reattempt(awb: str, body: dict, idempotency_key: str | None = Header(default=None)):
            def apply():
                slot = body.get("slot")
                if slot not in ("morning", "afternoon", "evening"):
                    return 422, {"error": {"code": "BAD_SLOT", "message": "slot must be morning, afternoon or evening"}}
                try:
                    d = date.fromisoformat(body.get("date", ""))
                except ValueError:
                    d = None
                lo, hi = fake.today, fake.today + timedelta(days=3)
                if d is None or not (lo <= d <= hi) or d.weekday() == 6:
                    return 422, {"error": {"code": "BAD_DATE", "message": f"date must be between {lo} and {hi}"}}
                s = fake.shipments[awb]
                s["status"] = "REATTEMPT_SCHEDULED"
                fake.close_ndr(awb)
                s["next_attempt"] = {"date": body["date"], "slot": slot}
                detail = f"{body['date']} {slot}" + (f": {body['note']}" if body.get("note") else "")
                s["timeline"].append({"at": datetime.now(IST).isoformat(), "event": "REATTEMPT_SCHEDULED",
                                      "detail": detail})
                return 200, fake._view(awb)
            return idempotent(idempotency_key, apply)

        @app.post("/v1/shipments/{awb}/address")
        async def address(awb: str, body: dict, idempotency_key: str | None = Header(default=None)):
            def apply():
                pin = str(body.get("pincode", ""))
                if pin in UNSERVICEABLE or len(pin) != 6:
                    return 422, {"error": {"code": "NOT_SERVICEABLE", "message": "We do not deliver to this pincode"}}
                s = fake.shipments[awb]
                s["address"] = {k: body.get(k) for k in ("line1", "landmark", "city", "pincode")}
                s["timeline"].append({"at": datetime.now(IST).isoformat(), "event": "ADDRESS_UPDATED", "detail": pin})
                return 200, fake._view(awb)
            return idempotent(idempotency_key, apply)

        @app.post("/v1/shipments/{awb}/payment-mode")
        async def payment_mode(awb: str, body: dict, idempotency_key: str | None = Header(default=None)):
            def apply():
                s = fake.shipments[awb]
                s["payment_mode"] = "PREPAID_PENDING"
                s["payment_link"] = f"https://pay.dellivery.example/{awb}"
                s["timeline"].append({"at": datetime.now(IST).isoformat(), "event": "PAYMENT_LINK_SENT",
                                      "detail": "prepaid"})
                return 200, fake._view(awb)
            return idempotent(idempotency_key, apply)

        @app.post("/v1/shipments/{awb}/rto")
        async def rto(awb: str, body: dict, idempotency_key: str | None = Header(default=None)):
            def apply():
                s = fake.shipments[awb]
                s["status"] = "RTO_CONFIRMED"
                fake.close_ndr(awb)
                s["timeline"].append({"at": datetime.now(IST).isoformat(), "event": "RTO_CONFIRMED",
                                      "detail": body.get("reason", "")})
                return 200, fake._view(awb)
            return idempotent(idempotency_key, apply)

        @app.post("/v1/sandbox/ndr")
        async def sandbox_ndr(body: dict):
            n = fake.add_ndr(body.get("reason_code") or "CUSTOMER_NOT_REACHABLE", language=body.get("language"))
            n["customer"]["name"] = body.get("customer_name") or n["customer"]["name"]
            return copy.deepcopy(n)

        @app.post("/v1/webhooks")
        async def webhooks(body: dict):
            fake.webhooks.append(body.get("url", ""))
            return {"ok": True, "url": body.get("url")}

        @app.post("/v1/shipments/{awb}/opt-out")
        async def opt_out(awb: str, idempotency_key: str | None = Header(default=None)):
            def apply():
                fake.shipments[awb]["opted_out"] = True
                fake.shipments[awb]["timeline"].append(
                    {"at": datetime.now(IST).isoformat(), "event": "CUSTOMER_OPTED_OUT", "detail": ""})
                return 200, fake._view(awb)
            return idempotent(idempotency_key, apply)

        return app


class FaultyTransport(httpx.AsyncBaseTransport):
    """Wraps the ASGI transport. Each request takes the next fault from the queue; an empty queue means normal."""

    def __init__(self, app: FastAPI, faults: list[str] | None = None, retry_after: str = "1"):
        self.inner = httpx.ASGITransport(app=app)
        self.faults = list(faults or [])
        self.retry_after = retry_after
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        fault = self.faults.pop(0) if self.faults else None
        if fault == "500":
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "flaky"}})
        if fault == "429":
            return httpx.Response(429, headers={"Retry-After": self.retry_after},
                                  json={"error": {"code": "RATE_LIMITED", "message": "slow down"}})
        if fault == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        response = await self.inner.handle_async_request(request)
        if fault == "commit_then_500":
            await response.aread()
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "flaky"}})
        if fault == "lost_ack":
            await response.aread()
            raise httpx.ReadTimeout("response lost", request=request)
        return response
