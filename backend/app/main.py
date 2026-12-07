import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api import (
    admin,
    admin_reports,
    auth,
    live,
    mobile,
    mobile_stream,
    officer_reports,
    officer_tools,
    offices,
    pipelines,
    reports,
    streams,
    system,
    transcription,
    websocket,
)
from app.core.config import settings
from app.db import Base, engine
from app.services import fcm, voice_settings

# uvicorn only shows INFO lines from its own loggers.
logger = logging.getLogger("uvicorn.error")

HEALTH_DB_TIMEOUT_SECONDS = 2.0


def log_readiness() -> None:
    """One line on how this server is set up. No secrets."""
    voice = voice_settings.current()
    logger.info(
        "Equal API ready: environment=%s cors_origins=%d audio_analysis=%s "
        "scream_threshold=%.2f fear_threshold=%.2f distress_threshold=%.2f fcm=%s recognition=%s",
        settings.environment,
        len(settings.cors_origin_list),
        "on" if voice.audio_analysis_enabled else "off",
        voice.audio_scream_threshold,
        voice.audio_fear_threshold,
        voice.audio_distress_threshold,
        "configured" if fcm.is_configured() else "unconfigured",
        re.sub(r"//[^/]*@", "//", settings.isl_recognition_url),  # drops any user:password
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.environment == "production" and (
        settings.secret_key == "development-only-change-me" or len(settings.secret_key) < 32
    ):
        raise RuntimeError("Set SECRET_KEY to a random value of at least 32 characters")
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    settings.recording_dir.mkdir(parents=True, exist_ok=True)
    if settings.environment == "test":
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    await voice_settings.load()
    log_readiness()
    yield


app = FastAPI(
    title="Equal API",
    version="1.0.0",
    description=(
        "Equal: emergency reporting for Deaf and non-speaking people, and the responder "
        "console behind it. Report access is scoped to the signed-in reporter or the "
        "responsible office; management is gated by role permissions."
    ),
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

rate_windows: dict[str, deque[float]] = defaultdict(deque)


@app.middleware("http")
async def security_and_rate_limit(request: Request, call_next):
    if request.method == "OPTIONS" or request.url.path == "/health":
        return await call_next(request)
    client = request.client.host if request.client else "unknown"
    key = f"{client}:{request.method}:{request.url.path}"
    now = time.monotonic()
    window = rate_windows[key]
    while window and window[0] < now - 60:
        window.popleft()
    if "/auth/" in request.url.path:
        limit = settings.auth_requests_per_minute
    elif request.method in {"GET", "HEAD"}:
        limit = settings.read_requests_per_minute
    else:
        limit = settings.write_requests_per_minute
    if len(window) >= limit:
        return JSONResponse(
            status_code=429,
            content={
                "detail": "The dashboard is updating too quickly. Please try again in a moment."
            },
            headers={"Retry-After": "2"},
        )
    window.append(now)
    response = await call_next(request)
    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(max(0, limit - len(window)))
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(self), geolocation=(self), microphone=(self)"
    return response


@app.exception_handler(Exception)
async def unexpected_error(_request: Request, _exc: Exception):
    return JSONResponse(
        status_code=500, content={"detail": "Something went wrong. Please try again."}
    )


for api_router in (
    auth.router,
    reports.router,
    officer_reports.router,
    officer_tools.router,
    pipelines.router,
    system.router,
    offices.router,
    streams.router,
    transcription.router,
    admin.router,
    admin_reports.router,
    live.router,
    websocket.router,
):
    app.include_router(api_router, prefix="/api/v1")

# The Equal mobile app, mounted away from the routes above. It asks for
# POST /reports, GET /reports/{id} and GET /auth/me too, in incompatible shapes
# — different id types, a five-value status against seven — so sharing paths
# would mean breaking one client to serve the other. The app's base address is
# runtime configuration, so pointing it at https://host/app costs nothing.
app.include_router(mobile.router, prefix="/app")
app.include_router(mobile_stream.router, prefix="/app")


@app.get("/health", tags=["Operations"])
async def health() -> JSONResponse:
    try:
        # A busy pool would otherwise hold the probe for 30 seconds.
        async with asyncio.timeout(HEALTH_DB_TIMEOUT_SECONDS), engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error("health check: database unavailable (%s)", type(exc).__name__)
        return JSONResponse(status_code=503, content={"status": "error", "db": "error"})
    return JSONResponse({"status": "ok", "db": "ok"})
