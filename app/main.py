"""FastAPI entry point: health checks, the eval API, the ops console, the customer web chat and the
TMS webhook. One service serves all of it (Render's free hours cover one always-on service)."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app import __version__
from app.api.chat import conversation_for
from app.api.chat import router as chat_router
from app.api.console import router as console_router
from app.api.eval import router as eval_router
from app.api.webhooks import router as webhooks_router
from app.auth import ensure_users
from app.config import get_settings
from app.db import get_engine
from app.jobs import BackgroundWorker
from app.logging_setup import configure_logging
from app.services import build_services

log = logging.getLogger("app")

STATIC = Path(__file__).parent / "static"
# The console and chat pages load only their own files; nothing inline, nothing from elsewhere.
PAGE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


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
    try:
        if await ensure_users(app.state.services):
            log.info("console users created or updated")
    except Exception:  # the console stays locked, but the agent and eval API keep working
        log.exception("could not create the console users")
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
app.include_router(console_router)
app.include_router(chat_router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # Chat links carry their token in the path: never send it to another site as a referrer.
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    path = request.url.path
    if path.startswith(("/console", "/chat", "/static")):
        response.headers.setdefault("Content-Security-Policy", PAGE_CSP)
        response.headers.setdefault("X-Frame-Options", "DENY")
    return response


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


@app.get("/", response_model=None)
async def root(request: Request) -> Response | dict[str, str]:
    """Browsers go to the ops console; API clients get a short index."""
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/console", status_code=307)
    return {"service": "Dellivery NDR Rescue", "console": "/console", "docs": "/docs", "health": "/healthz"}


@app.get("/console", include_in_schema=False)
async def console_page() -> FileResponse:
    return FileResponse(STATIC / "console.html", headers={"Cache-Control": "no-cache"})


@app.get("/chat/{token}", include_in_schema=False)
async def chat_page(token: str, request: Request) -> FileResponse:
    try:
        conversation_for(request.app.state.services, token)
    except HTTPException:
        return FileResponse(STATIC / "chat-invalid.html", status_code=404)
    return FileResponse(STATIC / "chat.html", headers={"Cache-Control": "no-cache"})
