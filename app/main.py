"""FastAPI entry point. Day 1: health check and the app skeleton. Later days add routers here."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import __version__
from app.config import get_settings
from app.db import get_engine
from app.logging_setup import configure_logging

log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    settings = get_settings()
    log.info("starting ndr-rescue %s env=%s eval_endpoints=%s", __version__, settings.app_env,
             settings.eval_endpoints_enabled)
    yield
    await get_engine().dispose()


app = FastAPI(title="Dellivery NDR Rescue", version=__version__, lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """Liveness and readiness. Render's health check hits this path."""
    db_ok = True
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:  # report the failure, don't crash the probe
        log.error("health check: database unreachable: %s", type(exc).__name__)
        db_ok = False
    body = {"status": "ok" if db_ok else "degraded", "version": __version__, "db": db_ok}
    return JSONResponse(body, status_code=200 if db_ok else 503)


@app.get("/")
async def root() -> dict[str, str]:
    return {"service": "Dellivery NDR Rescue", "docs": "/docs", "health": "/healthz"}
