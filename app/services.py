"""Process-wide services: database sessions, TMS clients, the optional LLM, clock and per-conversation locks.

Built once in the app lifespan (or lazily on first use) and stored on `app.state.services`. Tests
build their own with a fake TMS, a temporary database and a fixed clock.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.dates import SlotWindow, parse_slot_windows
from app.agent.llm import LLMExtractor, build_extractor
from app.config import Settings
from app.db import get_sessionmaker
from app.tms import RetryPolicy, TMSClient
from app.tms.ratelimit import limiter_for_key

# A customer is waiting on the reply: retry for seconds, not minutes. The outbox keeps anything
# that is still unresolved after this.
INTERACTIVE_RETRY = dict(max_attempts=6, base_delay=0.5, max_delay=4.0)


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class Services:
    settings: Settings
    sessionmaker: async_sessionmaker[AsyncSession]
    tms_factory: Callable[[str], TMSClient]
    llm: LLMExtractor | None = None
    clock: Callable[[], datetime] = _utcnow
    http: httpx.AsyncClient | None = None
    windows: dict[str, SlotWindow] = field(default_factory=dict)
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    # The scheduler skips the database until this time, so an idle app lets the database sleep
    # (Neon free plan). None = look on the next pass. Every finished API request and every ingest
    # wakes it; `activity_seq` tells a pass that something happened while it was running.
    scheduler_due_at: datetime | None = None
    activity_seq: int = 0
    # Demo seeding from the console (app/api/console.py): its progress, and the task running it.
    seed: dict[str, Any] = field(default_factory=dict)
    background: set[asyncio.Task] = field(default_factory=set)

    def __post_init__(self) -> None:
        if not self.windows:
            self.windows = parse_slot_windows(self.settings.slot_windows)

    def wake_scheduler(self) -> None:
        """Something may have become due (a message, an opener, an outbox row): look on the next pass."""
        self.activity_seq += 1
        self.scheduler_due_at = None

    def lock_for(self, key: str) -> asyncio.Lock:
        """One lock per conversation (and per NDR at start), so two quick "yes" messages cannot both write."""
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def aclose(self) -> None:
        if self.http is not None:
            await self.http.aclose()


def build_services(settings: Settings) -> Services:
    # One shared connection pool for every TMS key (Day 1 review: a client per request leaked pools).
    http = httpx.AsyncClient(base_url=settings.tms_base_url, timeout=settings.tms_timeout_seconds)

    def tms_factory(api_key: str) -> TMSClient:
        limiter = limiter_for_key(api_key, limit=settings.tms_rate_limit_per_minute,
                                  write_reserve=settings.tms_write_reserve, burst=settings.tms_burst or None)
        return TMSClient(api_key, http=http, limiter=limiter, retry=RetryPolicy(**INTERACTIVE_RETRY))

    llm = None
    if settings.llm_enabled:
        llm = build_extractor(settings.anthropic_api_key, settings.llm_model, settings.llm_timeout_seconds,
                              settings.usd_to_inr)
    return Services(settings=settings, sessionmaker=get_sessionmaker(), tms_factory=tms_factory, llm=llm, http=http)
