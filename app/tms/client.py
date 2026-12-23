"""Client for the Dellivery TMS sandbox.

Guarantees (ARCHITECTURE.md sections 2 and 3):
- reads every page of the NDR feed (`next_page` until null; the server caps per_page at 50)
- stays under 30 requests per minute per key, with slots kept back for writes
- retries 5xx, 429 (honouring Retry-After) and network errors with increasing, jittered backoff
- never retries other 4xx errors (BAD_DATE, NOT_SERVICEABLE, ...)
- every shipment write needs an Idempotency-Key. Retries resend the *same* key, so a lost
  acknowledgement can never become a second booking. The sandbox replays the first response for
  a repeated key, and a new key would create a duplicate.
"""

import asyncio
import logging
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.tms.errors import TMSAuthError, TMSRejected, TMSUnavailable
from app.tms.ratelimit import Priority, SlidingWindowLimiter, limiter_for_key

log = logging.getLogger("tms")

DEFAULT_BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
MAX_PER_PAGE = 50
PINCODE_RE = re.compile(r"[1-9]\d{5}")


def _seg(value: str) -> str:
    """Escape one URL path segment so an AWB like '../x' or 'a/b' cannot change the route."""
    return quote(str(value), safe="")


def idempotency_key(ndr_id: str, action: str, version: int = 1) -> str:
    """Fixed per (NDR, action). Derived from data, never random, so every retry sends the same key."""
    return f"ndr:{ndr_id}:{action}:v{version}"


@dataclass
class RetryPolicy:
    max_attempts: int = 6
    base_delay: float = 0.5
    max_delay: float = 8.0
    rng: random.Random = field(default_factory=random.Random)

    def backoff(self, attempt: int) -> float:
        """'Equal jitter': delay is half fixed, half random, so waits grow while retries stay spread out.

        attempt 0 waits 0.25-0.5 s, then 0.5-1, 1-2, 2-4, 4-8, 4-8 s ...
        """
        ceiling = min(self.max_delay, self.base_delay * (2**attempt))
        return ceiling / 2 + self.rng.uniform(0, ceiling / 2)


@dataclass
class WriteResult:
    data: dict[str, Any]
    replayed: bool  # True when the TMS answered from its idempotency cache (the write had already landed)


def parse_retry_after(value: str | None, default: float = 2.0) -> float:
    if not value:
        return default
    try:
        return max(float(value), 0.0)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            return max((when - datetime.now(UTC)).total_seconds(), 0.0)
        except (TypeError, ValueError):
            return default


class TMSClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        http: httpx.AsyncClient | None = None,
        limiter: SlidingWindowLimiter | None = None,
        retry: RetryPolicy | None = None,
        timeout: float = 10.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if not api_key:
            raise ValueError("TMS api_key is required")
        self._api_key = api_key
        self._http = http or httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._owns_http = http is None
        self._limiter = limiter or limiter_for_key(api_key)
        self._retry = retry or RetryPolicy()
        self._sleep = sleep

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "TMSClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ core

    async def _request(
        self,
        method: str,
        path: str,
        *,
        route: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        priority: Priority = "read",
    ) -> httpx.Response:
        """Send one logical request, retrying temporary failures.

        `route` is a template such as "/v1/pincodes/{pin}". Logs use it instead of the real path,
        so no pincode or other customer data reaches the logs.
        """
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        maybe_committed = False
        last_problem = "no attempt made"
        for attempt in range(self._retry.max_attempts):
            await self._limiter.acquire(priority)
            try:
                resp = await self._http.request(method, path, params=params, json=json, headers=headers)
            except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                # No connection was made, so nothing was sent and nothing can have been applied.
                last_problem = f"timeout ({type(exc).__name__})"
            except httpx.TimeoutException as exc:
                # The request may have reached the server and been applied: a possible lost acknowledgement.
                maybe_committed = maybe_committed or method != "GET"
                last_problem = f"timeout ({type(exc).__name__})"
            except httpx.TransportError as exc:
                # A connect error means nothing was sent. Other transport errors might have sent the request.
                if not isinstance(exc, httpx.ConnectError):
                    maybe_committed = maybe_committed or method != "GET"
                last_problem = f"network error ({type(exc).__name__})"
            else:
                status = resp.status_code
                if status < 400:
                    log.info("%s %s -> %s (attempt %d)", method, route, status, attempt + 1)
                    return resp
                if status == 401:
                    raise TMSAuthError("TMS rejected the API key (401)")
                if status == 429:
                    wait = parse_retry_after(resp.headers.get("Retry-After"))
                    self._limiter.block_for(wait)
                    last_problem = f"429 rate limited (Retry-After {wait:.1f}s)"
                    log.warning("%s %s -> 429, blocking key for %.1fs", method, route, wait)
                    continue  # the limiter enforces the wait before the next attempt
                if status >= 500:
                    maybe_committed = maybe_committed or method != "GET"
                    last_problem = f"HTTP {status}"
                else:
                    code, message = _error_fields(resp)
                    log.warning("%s %s -> %s %s (not retried)", method, route, status, code)
                    raise TMSRejected(status, code, message)

            delay = self._retry.backoff(attempt)
            log.warning(
                "%s %s attempt %d failed: %s; retrying in %.2fs",
                method, route, attempt + 1, last_problem, delay,
            )
            await self._sleep(delay)

        raise TMSUnavailable(
            f"{method} {route} failed after {self._retry.max_attempts} attempts: {last_problem}",
            maybe_committed=maybe_committed,
        )

    async def _write(self, path: str, route: str, body: dict[str, Any], key: str) -> WriteResult:
        if not key:
            raise ValueError("shipment writes require an Idempotency-Key")
        resp = await self._request("POST", path, route=route, json=body, idempotency_key=key, priority="write")
        replayed = resp.headers.get("idempotent-replay", "").lower() == "true"
        return WriteResult(data=resp.json(), replayed=replayed)

    # ------------------------------------------------------------------ reads

    async def ndr_page(self, status: str = "open", page: int = 1, per_page: int = MAX_PER_PAGE,
                       priority: Priority = "read") -> dict[str, Any]:
        """One page of the feed: {data, page, per_page, total, next_page}. The feed is in insertion
        order, so new NDRs appear on the last page (sandbox, checked 2026-12-22)."""
        resp = await self._request(
            "GET", "/v1/ndr", route="/v1/ndr",
            params={"status": status, "page": page, "per_page": min(per_page, MAX_PER_PAGE)}, priority=priority,
        )
        return resp.json()

    async def iter_ndrs(self, status: str = "open", per_page: int = MAX_PER_PAGE,
                        priority: Priority = "read") -> AsyncIterator[dict[str, Any]]:
        """Yield every NDR across all pages. Stops when next_page is null."""
        page: int | None = 1
        seen_pages = 0
        max_pages: int | None = None
        while page is not None:
            body = await self.ndr_page(status, page, per_page, priority)
            for event in body.get("data", []):
                yield event
            seen_pages += 1
            if body.get("total") is not None:
                # Recomputed on every page: new NDRs can arrive while we paginate and raise the total.
                size = body.get("per_page") or MAX_PER_PAGE
                max_pages = -(-int(body["total"]) // int(size)) + 1  # ceil, plus one spare page
            next_page = body.get("next_page")
            if next_page is not None and (next_page == page or (max_pages and seen_pages >= max_pages)):
                log.error("pagination looks stuck (page=%s next=%s); stopping", page, next_page)
                break
            page = next_page

    async def list_ndrs(self, status: str = "open", priority: Priority = "read") -> list[dict[str, Any]]:
        return [e async for e in self.iter_ndrs(status, priority=priority)]

    async def get_ndr_by_awb(self, awb: str) -> dict[str, Any] | None:
        resp = await self._request("GET", "/v1/ndr", route="/v1/ndr?awb", params={"awb": awb})
        data = resp.json().get("data", [])
        return data[0] if data else None

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        resp = await self._request("GET", f"/v1/shipments/{_seg(awb)}", route="/v1/shipments/{awb}")
        return resp.json()

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        """Returns {pincode, valid, serviceable}. A malformed pincode is answered locally, without a call."""
        pincode = str(pincode).strip()
        if not PINCODE_RE.fullmatch(pincode):
            return {"pincode": pincode, "valid": False, "serviceable": False}
        resp = await self._request("GET", f"/v1/pincodes/{pincode}", route="/v1/pincodes/{pin}")
        return resp.json()

    # ------------------------------------------------------------------ writes

    async def schedule_reattempt(self, awb: str, date: str, slot: str, note: str, *, key: str) -> WriteResult:
        return await self._write(
            f"/v1/shipments/{_seg(awb)}/reattempt", "/v1/shipments/{awb}/reattempt",
            {"date": date, "slot": slot, "note": note}, key,
        )

    async def update_address(
        self, awb: str, *, line1: str, landmark: str, city: str, pincode: str, key: str
    ) -> WriteResult:
        return await self._write(
            f"/v1/shipments/{_seg(awb)}/address", "/v1/shipments/{awb}/address",
            {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}, key,
        )

    async def switch_to_prepaid(self, awb: str, *, key: str) -> WriteResult:
        return await self._write(
            f"/v1/shipments/{_seg(awb)}/payment-mode", "/v1/shipments/{awb}/payment-mode", {"mode": "prepaid"}, key
        )

    async def confirm_rto(self, awb: str, reason: str, *, key: str) -> WriteResult:
        return await self._write(f"/v1/shipments/{_seg(awb)}/rto", "/v1/shipments/{awb}/rto", {"reason": reason}, key)

    async def opt_out(self, awb: str, *, key: str) -> WriteResult:
        return await self._write(f"/v1/shipments/{_seg(awb)}/opt-out", "/v1/shipments/{awb}/opt-out", {}, key)

    async def register_webhook(self, url: str) -> dict[str, Any]:
        resp = await self._request("POST", "/v1/webhooks", route="/v1/webhooks", json={"url": url}, priority="write")
        return resp.json()

    async def sandbox_create_ndr(self, reason_code: str, language: str, customer_name: str,
                                 priority: Priority = "write") -> dict[str, Any]:
        """Sandbox only: create a fresh NDR (the eval harness, and the console's demo seeding at
        background priority, so it never competes with a customer's booking)."""
        resp = await self._request(
            "POST", "/v1/sandbox/ndr", route="/v1/sandbox/ndr",
            json={"reason_code": reason_code, "language": language, "customer_name": customer_name},
            priority=priority,
        )
        return resp.json()

    @staticmethod
    async def create_sandbox_tenant(name: str, base_url: str = DEFAULT_BASE_URL) -> dict[str, Any]:
        """POST /v1/sandbox/tenants returns {tenant_id, api_key, ndr_events}. The key is a secret: never log it."""
        async with httpx.AsyncClient(base_url=base_url, timeout=15) as http:
            resp = await http.post("/v1/sandbox/tenants", json={"name": name})
            resp.raise_for_status()
            return resp.json()


def _error_fields(resp: httpx.Response) -> tuple[str, str]:
    try:
        err = resp.json().get("error", {})
        return str(err.get("code", f"HTTP_{resp.status_code}")), str(err.get("message", ""))
    except ValueError:
        return f"HTTP_{resp.status_code}", resp.text[:200]
