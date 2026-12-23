"""FastAPI entry point: health check, the eval API, and (later days) the console and web chat."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import __version__
from app.api.eval import router as eval_router
from app.api.webhooks import router as webhooks_router
from app.config import get_settings
from app.db import get_engine
from app.jobs import BackgroundWorker
from app.logging_setup import configure_logging
from app.services import build_services

log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    settings = get_settings()
    log.info("starting ndr-rescue %s env=%s eval_endpoints=%s", __version__, settings.app_env,
             settings.eval_endpoints_enabled)
    if settings.app_env == "production" and settings.insecure_defaults():
        log.warning("insecure default secrets in production: %s", ", ".join(settings.insecure_defaults()))
    if getattr(app.state, "services", None) is None:
        app.state.services = build_services(settings)
    log.info("llm extractor: %s", "on" if app.state.services.llm else "off (rules only)")
    worker = None
    if settings.background_jobs_enabled:
        worker = BackgroundWorker(app.state.services)
        worker.start()
        log.info("background jobs: scheduler on, poller %s", "on" if worker.poller else "off (no TMS_API_KEY)")
    yield
    if worker is not None:
        await worker.stop()
    await app.state.services.aclose()
    await get_engine().dispose()


app = FastAPI(title="Dellivery NDR Rescue", version=__version__, lifespan=lifespan)
app.include_router(eval_router)
app.include_router(webhooks_router)


@app.middleware("http")
async def wake_scheduler_after_api_requests(request: Request, call_next):
    """An API request may have created something that becomes due (a message, an outbox row).

    The scheduler is woken after the response, when the request's data is committed. Health checks and
    keep-warm pings never wake it, so an idle app lets the database sleep.
    """
    response = await call_next(request)
    services = getattr(request.app.state, "services", None)
    if services is not None and request.url.path.startswith("/api/"):
        services.wake_scheduler()
    return response


@app.api_route("/livez", methods=["GET", "HEAD"])
async def livez() -> dict[str, str]:
    """Liveness without touching the database: Render's health check and keep-warm pings use this.
    HEAD is allowed because some uptime monitors send HEAD by default."""
    return {"status": "ok", "version": __version__}


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """Readiness, including a database round trip. Wakes a sleeping database, so keep pings on /livez."""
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
