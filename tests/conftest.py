import os

import httpx
import pytest

# Tests never touch a real database or the real TMS.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from app.tms.client import RetryPolicy, TMSClient  # noqa: E402
from app.tms.ratelimit import SlidingWindowLimiter  # noqa: E402
from tests.fake_tms import API_KEY, FakeTMS, FaultyTransport  # noqa: E402


class FakeClock:
    """A virtual clock. `sleep` moves time forward at once and records each wait, so tests never really wait."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake_tms() -> FakeTMS:
    return FakeTMS(n_ndrs=120)


@pytest.fixture
def make_client(fake_tms):
    """Build a TMSClient wired to the fake TMS, with chosen faults and virtual time.

    Returns (client, transport, backoff_clock, limiter_clock). Backoff sleeps and rate-limit waits
    are recorded on separate clocks so tests can check each on its own.
    """

    def _make(faults: list[str] | None = None, max_attempts: int = 6, limit: int = 1000, write_reserve: int = 5):
        transport = FaultyTransport(fake_tms.app, faults)
        backoff_clock = FakeClock()
        limiter_clock = FakeClock()
        http = httpx.AsyncClient(transport=transport, base_url="http://fake-tms")
        limiter = SlidingWindowLimiter(limit=limit, write_reserve=write_reserve,
                                       clock=limiter_clock, sleep=limiter_clock.sleep)
        client = TMSClient(API_KEY, http=http, limiter=limiter,
                           retry=RetryPolicy(max_attempts=max_attempts), sleep=backoff_clock.sleep)
        return client, transport, backoff_clock, limiter_clock

    return _make
