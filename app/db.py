"""Async SQLAlchemy engine and session factory."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

from sqlalchemy import DateTime, event
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

from app.config import get_settings


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware datetimes on every backend.

    Postgres keeps the offset, but SQLite (unit tests, local dev) returns naive values, and comparing
    naive with aware datetimes raises TypeError. Values are stored as UTC and always come back aware.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given to a UTC column; use datetime.now(UTC)")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def make_engine(url: str, **kwargs) -> AsyncEngine:
    """Create an engine. On SQLite, foreign keys are switched on so local runs and tests fail the way Postgres does.

    SQLite ignores FOREIGN KEY constraints unless each connection asks for them. Without this, a child row
    flushed before its parent passes every SQLite test and only fails in production (it happened once).
    """
    engine = create_async_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine.sync_engine, "connect")
        def _fk_on(dbapi_conn, _record) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    return engine


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine, _sessionmaker
    if _engine is None:
        url = get_settings().async_database_url
        pool: dict = {}
        if url.startswith("postgresql"):
            # A message turn can wait a minute or more for a TMS rate-limit slot while it holds a connection. The
            # default pool (5 + 10, 30 s timeout) ran out with 30 customers on one TMS key in the load test.
            # 30 connections is well inside Neon's limit for its smallest compute.
            pool = {"pool_size": 10, "max_overflow": 20, "pool_timeout": 60}
        _engine = make_engine(url, pool_pre_ping=True, **pool)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _sessionmaker is not None
    return _sessionmaker


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session
