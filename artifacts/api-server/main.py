"""CRRNT FastAPI server.

Architecture v3:
  - All data stored in Railway PostgreSQL (asyncpg connection pool)
  - Local JWT auth (bcrypt password hashing, JWT validated per-request)
  - APScheduler for daily ingestion (08:00 ET) and cleanup (03:00 ET)
  - Jinja2 admin portal at /admin (HTTP Basic Auth)

Two service roles share this codebase (SERVICE_ROLE env):
  - unset / "app" (default): the full app backend above, unchanged.
  - "public_api": a separate Railway service for marketplace buyers.
    Mounts only health + the read-only /v1 router, never starts the
    scheduler (so ingestion, digest email, push, and cleanup cannot
    double-run), and needs no admin/JWT secrets. Its one AI secret is
    ANTHROPIC_API_KEY for POST /v1/summarize (503 until set; the read
    endpoints work without it). See PUBLIC_API.md.
"""
from __future__ import annotations

import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from routes import health, public_api
from services import db, log_buffer, metrics, rate_limit
from services.rate_limit import SlidingWindowLimiter

SERVICE_ROLE = os.environ.get("SERVICE_ROLE", "app").strip().lower()
PUBLIC_API_ROLE = SERVICE_ROLE == "public_api"

if not PUBLIC_API_ROLE:
    from routes import stocks
    from routes import auth as auth_routes
    from routes import stories as stories_routes
    from routes import onboarding as onboarding_routes
    from routes import admin_portal
    from services import scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("crrnt")
log.addHandler(log_buffer.handler)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("CRRNT API starting up (role=%s)", SERVICE_ROLE)

    if not os.environ.get("DATABASE_URL"):
        log.warning("DATABASE_URL is not set — database calls will fail")
    else:
        await db.init_pool()

    if PUBLIC_API_ROLE:
        # No scheduler here, ever: ingestion, digest email, push, and
        # cleanup belong to the app service alone.
        if not os.environ.get("RAPIDAPI_PROXY_SECRET") and \
                os.environ.get("PUBLIC_API_ALLOW_ANONYMOUS") != "1":
            log.warning(
                "RAPIDAPI_PROXY_SECRET is not set — /v1 will fail closed"
            )
    else:
        if not os.environ.get("JWT_SECRET"):
            log.warning("JWT_SECRET is not set — auth will fail")
        await scheduler.start()

    try:
        yield
    finally:
        if not PUBLIC_API_ROLE:
            scheduler.shutdown()
        await db.close_pool()
        log.info("CRRNT API shutting down")


app = FastAPI(
    title="Daily News Summary API by CRRNT" if PUBLIC_API_ROLE else "CRRNT API",
    version="1.0.0" if PUBLIC_API_ROLE else "2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


_general_limiter = SlidingWindowLimiter(limit=60, window=60.0)
_expensive_limiter = SlidingWindowLimiter(limit=10, window=60.0)
_EXPENSIVE_SEGMENTS = ("/audio", "/personalized-audio")
# Public /v1 backstops. Marketplace quotas are the real limit; these
# only stop abuse. Bucketed per RapidAPI buyer below, because proxy
# traffic would otherwise share one IP bucket across all buyers.
_public_limiter = SlidingWindowLimiter(limit=600, window=60.0)
_public_audio_limiter = SlidingWindowLimiter(limit=120, window=60.0)
# Summarize generates fresh text at real model cost: 20/min per buyer,
# on top of the monthly tier caps in routes/public_api.py.
_public_summarize_limiter = SlidingWindowLimiter(limit=20, window=60.0)


@app.middleware("http")
async def _rate_limit_middleware(request: Request, call_next):
    # /admin is limited separately (failed logins, see admin_portal._verify_admin)
    # so its auto-refreshing logs page doesn't eat into a general budget.
    path = request.url.path
    if path.startswith("/admin") or "/health" in path:
        return await call_next(request)

    is_expensive = any(seg in path for seg in _EXPENSIVE_SEGMENTS)
    if path.startswith("/v1/"):
        if path == "/v1/summarize":
            limiter = _public_summarize_limiter
        elif is_expensive:
            limiter = _public_audio_limiter
        else:
            limiter = _public_limiter
        buyer = request.headers.get("x-rapidapi-user", "").strip()
        key = f"rapidapi:{buyer}" if buyer else rate_limit.client_ip(request)
    else:
        limiter = _expensive_limiter if is_expensive else _general_limiter
        key = rate_limit.client_ip(request)

    retry_after = limiter.retry_after(key)
    if retry_after:
        return JSONResponse(
            status_code=429,
            content={"detail": f"Rate limit exceeded. Try again in {retry_after} seconds."},
            headers={"Retry-After": str(retry_after)},
        )

    limiter.record(key)
    return await call_next(request)


@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):
    start = time.monotonic()
    response = await call_next(request)
    elapsed_ms = (time.monotonic() - start) * 1000
    metrics.record(request.method, request.url.path, response.status_code, elapsed_ms)
    return response


# Public /v1 usage analytics (admin Public API page). Registered last so
# it wraps the rate limiter too: auth rejections and 429s are logged, not
# just successful calls. Fire-and-forget inside; see routes/public_api.py.
app.middleware("http")(public_api.usage_logging_middleware)

# ── API routes ────────────────────────────────────────────────────────────────
if PUBLIC_API_ROLE:
    # Healthcheck only; /api/config is app client config, not public API.
    # HEAD too: RapidAPI's health checker probes with HEAD.
    app.get("/api/healthz", tags=["health"])(health.healthz)
    app.head("/api/healthz", tags=["health"])(health.healthz_head)
else:
    app.include_router(health.router, prefix="/api")
app.include_router(public_api.router)           # already prefixed /v1
if not PUBLIC_API_ROLE:
    app.include_router(stocks.router, prefix="/api")
    app.include_router(auth_routes.router)      # already prefixed /api/auth
    app.include_router(stories_routes.router)   # already prefixed /api/stories
    app.include_router(onboarding_routes.router)  # already prefixed /api/onboarding

# ── Legacy push token endpoint (backward compat with old app installs) ────────
from fastapi import Request
from pydantic import BaseModel

class PushTokenBody(BaseModel):
    token: str

async def register_push_token(body: PushTokenBody) -> dict:
    try:
        from services import push
        await push.add_token(body.token)
        return {"status": "registered"}
    except Exception:
        return {"status": "ok"}


async def unregister_push_token(body: PushTokenBody) -> dict:
    """In-app off switch: deletes this device's token so the server stops
    sending it pushes. Deliberately unauthenticated like registration —
    beta testers are guests, and a token is only ever its own device's."""
    try:
        from services import push

        await push.remove_token(body.token)
        return {"status": "removed"}
    except Exception:
        return {"status": "ok"}


# ── Beta feedback (Settings → suggestion box) ────────────────────────────────
# Deliberately unauthenticated: beta testers are guests (accounts are off),
# so there is no token to check. Messages are length-capped and stored in the
# beta_feedback table — nothing is emailed on submit. The morning digest
# batches every not-yet-emailed item into one email (see
# services/email_service.py::send_digest), and the admin portal Feedback page
# lists items individually for review. If the table does not exist yet (the
# one-time CREATE TABLE in schema.sql has not been run on this database),
# the endpoint returns 503 so the app shows an error instead of a fake
# success — it never silently drops a submission.
class FeedbackBody(BaseModel):
    message: str
    platform: str | None = None
    app_version: str | None = None


async def submit_feedback(body: FeedbackBody) -> dict:
    from fastapi import HTTPException

    message = (body.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Feedback message is empty")
    if len(message) > 2000:
        raise HTTPException(status_code=400, detail="Feedback is too long (max 2000 characters)")

    try:
        from services import db

        await db.insert_feedback(message, body.platform, body.app_version)
    except Exception as exc:
        log.warning("Beta feedback store failed: %s", exc)
        raise HTTPException(status_code=503, detail="Could not save feedback — please try again later")
    return {"status": "stored"}


# ── Anonymous usage metrics ───────────────────────────────────────────────────
# Two unauthenticated endpoints (beta testers are guests, same reasoning as
# feedback). Privacy: /install carries no identifier at all and only bumps
# an aggregate daily counter; /device carries a random UUID generated on
# the device and upserts one row (first_seen kept, last_seen refreshed).
# Neither endpoint accepts or stores IPs, names, emails, or accounts.
# The general rate-limit middleware already covers both paths. On DB
# failure both return 503 (not a fake ok) so the app leaves its flags
# unset and retries on the next launch — same contract as feedback.
_METRIC_PLATFORMS = ("ios", "android", "web")
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class MetricsInstallBody(BaseModel):
    platform: str
    app_version: str | None = None


class MetricsDeviceBody(BaseModel):
    device_id: str
    platform: str
    app_version: str | None = None
    internal: bool = False


async def record_install_metric(body: MetricsInstallBody) -> dict:
    from fastapi import HTTPException

    if body.platform not in _METRIC_PLATFORMS:
        return {"status": "ignored"}
    try:
        from services import db

        await db.record_install(body.platform)
    except Exception as exc:
        log.warning("Metrics install store failed: %s", exc)
        raise HTTPException(status_code=503, detail="Could not record install")
    return {"status": "ok"}


async def record_device_metric(body: MetricsDeviceBody) -> dict:
    from fastapi import HTTPException

    if body.platform not in _METRIC_PLATFORMS:
        return {"status": "ignored"}
    device_id = (body.device_id or "").lower()
    if not _UUID_RE.fullmatch(device_id):
        return {"status": "ignored"}
    try:
        from services import db

        await db.record_device(
            device_id,
            body.platform,
            (body.app_version or "unknown")[:32],
            internal=body.internal,
        )
    except Exception as exc:
        log.warning("Metrics device store failed: %s", exc)
        raise HTTPException(status_code=503, detail="Could not record device")
    return {"status": "ok"}


# ── Internal product analytics ────────────────────────────────────────────────
# The PostHog replacement: product events (story views, completions, saves,
# screen views) are stored in CRRNT's own database and read back only
# through the admin portal's Analytics page. Same contract as the metrics
# endpoints above: unauthenticated (guests), strict whitelist validation,
# unknown shapes are ignored, DB failure returns 503 so the app can retry.

_EVENT_TYPES = (
    "screen_view",
    "story_opened",
    "story_completed",
    "story_played",
    "story_saved",
    "story_unsaved",
    "story_shared",
    "feed_filter_selected",
)


class MetricsEventBody(BaseModel):
    device_id: str
    event: str
    story_id: str | None = None
    category: str | None = None
    platform: str
    app_version: str | None = None
    internal: bool = False


async def record_event_metric(body: MetricsEventBody) -> dict:
    from fastapi import HTTPException

    if body.platform not in _METRIC_PLATFORMS or body.event not in _EVENT_TYPES:
        return {"status": "ignored"}
    device_id = (body.device_id or "").lower()
    if not _UUID_RE.fullmatch(device_id):
        return {"status": "ignored"}
    try:
        from services import db

        await db.record_event(
            device_id,
            body.event,
            (body.story_id or "")[:64] or None,
            (body.category or "")[:32] or None,
            body.platform,
            (body.app_version or "unknown")[:32],
            internal=body.internal,
        )
    except Exception as exc:
        log.warning("Metrics event store failed: %s", exc)
        raise HTTPException(status_code=503, detail="Could not record event")
    return {"status": "ok"}


# App-only endpoints defined above (push, feedback, metrics) plus the
# admin portal. None of these mount in the public_api role.
if not PUBLIC_API_ROLE:
    app.post("/api/push-token", tags=["push"])(register_push_token)
    app.delete("/api/push-token", tags=["push"])(unregister_push_token)
    app.post("/api/feedback", tags=["feedback"])(submit_feedback)
    app.post("/api/metrics/install", tags=["metrics"])(record_install_metric)
    app.post("/api/metrics/device", tags=["metrics"])(record_device_metric)
    app.post("/api/metrics/event", tags=["metrics"])(record_event_metric)
    # ── Admin portal (Jinja2, HTTP Basic Auth) ────────────────────────
    app.include_router(admin_portal.router)     # already prefixed /admin


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
