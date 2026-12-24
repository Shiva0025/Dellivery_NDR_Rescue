"""Per-key sliding-window rate limiter with a reserve kept back for writes.

The TMS allows 30 requests per minute per key. Three priorities share the window:
- write: may use every slot (a customer's booking is never queued behind a feed scan)
- read: interactive reads (a customer is waiting), `limit - write_reserve` slots
- background: the NDR poller, `limit - write_reserve - background_headroom` slots, so a 41-page
  sweep always leaves room for interactive reads
A 429 from the server blocks the key for its Retry-After time.

Pacing (`burst`, off by default): a pure sliding window lets a burst use the whole minute's budget
in a few seconds, after which the next request waits for the window to slide. With `burst=N`, reads
and background requests are each limited to N of their own kind in any `window * N / limit` seconds;
each priority is paced only against itself and writes are never paced. Live runs (ARCHITECTURE.md)
showed it trims the worst wait when one key is driven past its budget, but makes ordinary replies
slower, so it is opt-in. The hard caps above always apply.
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
        self._paced: dict[str, deque[float]] = {"read": deque(), "background": deque()}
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
                own = self._paced.get(priority)
                if self.burst and own is not None:
                    span = self.window * self.burst / self.limit
                    while own and own[0] <= now - span:
                        own.popleft()
                    if len(own) >= self.burst:
                        wait = max(wait, own[-self.burst] + span - now)
                if wait <= 0:
                    self._stamps.append(now)
                    if self.burst and own is not None:  # only kept (and pruned) when pacing is on
                        own.append(now)
                    return
            await self._sleep(max(wait, 0.01))

    def block_for(self, seconds: float) -> None:
        """The server said 429: send nothing on this key until Retry-After has passed."""
        self._blocked_until = max(self._blocked_until, self._clock() + max(seconds, 0.0))


_registry: dict[str, SlidingWindowLimiter] = {}


# The TMS counts a request when it arrives; we count it when we decide to send it. Reusing a slot exactly
# 60 s later let the TMS see 31 in its window whenever an older request had taken a little longer to
# arrive (4 requests over the limit in the local load test). A 2 s margin absorbs that jitter.
ARRIVAL_MARGIN_SECONDS = 2.0


def limiter_for_key(api_key: str, *, limit: int = 30, write_reserve: int = 5,
                    burst: int | None = None) -> SlidingWindowLimiter:
    """One limiter per API key, shared by every client in this process. Keyed by hash, not the raw key."""
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    if digest not in _registry:
        _registry[digest] = SlidingWindowLimiter(limit=limit, write_reserve=write_reserve, burst=burst,
                                                 window_seconds=60.0 + ARRIVAL_MARGIN_SECONDS)
    return _registry[digest]
