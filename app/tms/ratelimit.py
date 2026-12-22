"""Per-key sliding-window rate limiter with a reserve kept back for writes.

The TMS allows 30 requests per minute per key. Three priorities share the window:
- write: may use every slot (a customer's booking is never queued behind a feed scan)
- read: interactive reads (a customer is waiting), `limit - write_reserve` slots
- background: the NDR poller, `limit - write_reserve - background_headroom` slots, so a 41-page
  sweep always leaves room for interactive reads
A 429 from the server blocks the key for its Retry-After time.

Pacing (`burst`): a pure sliding window lets a burst use the whole minute's budget in two seconds,
after which the next request waits almost a full minute. A live eval run showed exactly that: 3% of
replies took ~57 s. With `burst=6`, reads and background requests are also limited to 6 in any
`window * burst / limit` seconds (12 s for 30 a minute). Throughput is unchanged, but no single read
waits more than ~12 s unless demand really exceeds the budget. Writes skip the pacing: a customer who
just said "yes" is waiting, and the hard cap still applies.
"""

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Literal

Priority = Literal["read", "write", "background"]


class SlidingWindowLimiter:
    def __init__(
        self,
        limit: int = 30,
        window_seconds: float = 60.0,
        write_reserve: int = 5,
        background_headroom: int = 5,
        burst: int | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if not 0 <= write_reserve < limit:
            raise ValueError("write_reserve must be in [0, limit)")
        self.limit = limit
        self.window = window_seconds
        self.write_reserve = write_reserve
        self.background_headroom = max(0, min(background_headroom, limit - write_reserve - 1))
        self.burst = burst if burst and 0 < burst < limit else None
        self._clock = clock
        self._sleep = sleep
        self._stamps: deque[float] = deque()
        self._blocked_until = 0.0
        # No asyncio.Lock: the check-and-append below has no await inside it, so on one event loop it
        # is already atomic. A lock would also bind to the first loop that used it, and this limiter
        # is shared process-wide (tests and the app run different loops).

    def _cap(self, priority: Priority) -> int:
        if priority == "write":
            return self.limit
        if priority == "background":
            return self.limit - self.write_reserve - self.background_headroom
        return self.limit - self.write_reserve

    async def acquire(self, priority: Priority = "read") -> None:
        cap = self._cap(priority)
        while True:
            now = self._clock()
            while self._stamps and self._stamps[0] <= now - self.window:
                self._stamps.popleft()
            if now < self._blocked_until:
                wait = self._blocked_until - now
            else:
                wait = 0.0
                if len(self._stamps) >= cap:
                    # Wait until enough old requests fall out of the window to get below the cap.
                    wait = self._stamps[len(self._stamps) - cap] + self.window - now
                if self.burst and priority != "write" and len(self._stamps) >= self.burst:
                    span = self.window * self.burst / self.limit
                    wait = max(wait, self._stamps[-self.burst] + span - now)
                if wait <= 0:
                    self._stamps.append(now)
                    return
            await self._sleep(max(wait, 0.01))

    def block_for(self, seconds: float) -> None:
        """The server said 429: send nothing on this key until Retry-After has passed."""
        self._blocked_until = max(self._blocked_until, self._clock() + max(seconds, 0.0))


_registry: dict[str, SlidingWindowLimiter] = {}


def limiter_for_key(api_key: str, *, limit: int = 30, write_reserve: int = 5,
                    burst: int | None = None) -> SlidingWindowLimiter:
    """One limiter per API key, shared by every client in this process. Keyed by hash, not the raw key."""
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    if digest not in _registry:
        _registry[digest] = SlidingWindowLimiter(limit=limit, write_reserve=write_reserve, burst=burst)
    return _registry[digest]
