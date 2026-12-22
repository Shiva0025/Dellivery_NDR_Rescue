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


# --------------------------------------------------------------------------- agent / eval API fixtures

from dataclasses import dataclass, field  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app import models  # noqa: E402, F401  (registers the tables)
from app.config import Settings  # noqa: E402
from app.db import Base  # noqa: E402
from app.services import Services  # noqa: E402

# Monday 21 Dec 2026, 10:00 IST: tomorrow is Tuesday, so "kal" and "parso" are both bookable.
MONDAY_10_IST = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)


async def _no_sleep(_: float) -> None:
    return None


@dataclass
class AgentEnv:
    fake: FakeTMS
    services: Services
    http: httpx.AsyncClient
    faults: list[str] = field(default_factory=list)
    now: list[datetime] = field(default_factory=lambda: [MONDAY_10_IST])

    def set_now(self, when: datetime) -> None:
        self.now[0] = when

    async def start(self, awb: str, key: str = API_KEY) -> httpx.Response:
        return await self.http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": key})

    async def say(self, conversation_id: str, text: str) -> httpx.Response:
        return await self.http.post(f"/api/eval/conversations/{conversation_id}/messages", json={"text": text})


@pytest.fixture
async def agent_env(tmp_path):
    """The real FastAPI app wired to a fake TMS, a temporary SQLite database and a fixed clock."""
    from app.main import app

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    fake = FakeTMS(n_ndrs=3, today=MONDAY_10_IST.date())
    env_faults: list[str] = []
    transport = FaultyTransport(fake.app)
    transport.faults = env_faults  # tests append faults to env.faults
    tms_http = httpx.AsyncClient(transport=transport, base_url="http://fake-tms")

    def tms_factory(api_key: str) -> TMSClient:
        limiter = SlidingWindowLimiter(limit=10_000, write_reserve=5)
        return TMSClient(api_key, http=tms_http, limiter=limiter, retry=RetryPolicy(max_attempts=6), sleep=_no_sleep)

    now = [MONDAY_10_IST]
    settings = Settings(eval_endpoints_enabled=True, opt_out_scope="shipment", llm_enabled=False,
                        anthropic_api_key="", session_secret="test-secret", pii_hash_salt="test-salt")
    services = Services(settings=settings, sessionmaker=async_sessionmaker(engine, expire_on_commit=False),
                        tms_factory=tms_factory, clock=lambda: now[0])
    previous = getattr(app.state, "services", None)
    app.state.services = services
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app")
    env = AgentEnv(fake=fake, services=services, http=client, faults=env_faults, now=now)
    env.transport = transport  # type: ignore[attr-defined]
    try:
        yield env
    finally:
        await client.aclose()
        await tms_http.aclose()
        await engine.dispose()
        app.state.services = previous
