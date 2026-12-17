"""Public /v1 API for marketplace distribution (RapidAPI first).

Read-only, stateless, allowlisted. This surface sells CRRNT's own work
(rewritten headline, 3-bullet summary, one-liner, licensed image with
credits, narrated audio) and nothing else: publisher headlines, other
people's posts, sentiment, and internal fields never leave through here.

Auth model: RapidAPI's proxy injects X-RapidAPI-Proxy-Secret (a
per-listing secret) and X-RapidAPI-Subscription (BASIC/PRO/ULTRA/MEGA).
The plan header is only trusted when the secret matches, otherwise any
caller could fake a paid plan with curl. Usage analytics store one row
per request (endpoint, tier, status, valid category, response time) with
the buyer as a truncated SHA-256 hash of the RapidAPI username; the raw
username, IPs, query strings, and headers are never persisted. See
usage_logging_middleware below and /admin/api-analytics.

Responses are cached in memory with a short TTL. Stories change once a
day at ingestion, so a request here never triggers Claude, Fish, or
Grok; it serves a prebuilt payload or one database read per TTL window.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from services import audio_storage, db

log = logging.getLogger("crrnt.public_api")

router = APIRouter(prefix="/v1", tags=["public-api"])

WINDOW_DAYS = 7
CACHE_TTL_SECONDS = 600  # 10 minutes; stories change once a day.

ALLOWED_CATEGORIES = {
    "celebrity", "tech", "government", "sports",
    "business", "science", "entertainment",
    "world", "health",
}

DIGEST_FORMATS = {"email", "slack", "discord"}


class Tier(str, Enum):
    FREE = "free"
    PRO = "pro"
    BUSINESS = "business"


# Per-response story caps. Quotas (requests/month) are enforced by the
# marketplace; these caps are what a single response may contain.
TIER_CAPS: dict[Tier, dict[str, int]] = {
    Tier.FREE: {"category": 5, "all": 5},
    Tier.PRO: {"category": 20, "all": 50},
    Tier.BUSINESS: {"category": 20, "all": 50},
}

_PLAN_TO_TIER = {
    "BASIC": Tier.FREE,
    "PRO": Tier.PRO,
    "ULTRA": Tier.BUSINESS,
    "MEGA": Tier.BUSINESS,
    "CUSTOM": Tier.BUSINESS,
}


# ── Caller / tier resolution ─────────────────────────────────────────

async def resolve_tier(
    x_rapidapi_proxy_secret: Optional[str] = Header(default=None),
    x_rapidapi_subscription: Optional[str] = Header(default=None),
) -> Tier:
    """Resolve the caller's tier from RapidAPI proxy headers.

    Fail closed: if RAPIDAPI_PROXY_SECRET is not configured, the API
    only serves when PUBLIC_API_ALLOW_ANONYMOUS=1 (local/dev), and then
    only at the free tier unless a plan header is present for testing.
    """
    expected = os.environ.get("RAPIDAPI_PROXY_SECRET", "")
    if not expected:
        if os.environ.get("PUBLIC_API_ALLOW_ANONYMOUS") == "1":
            plan = (x_rapidapi_subscription or "BASIC").upper()
            return _PLAN_TO_TIER.get(plan, Tier.FREE)
        raise HTTPException(
            status_code=503,
            detail="Public API is not configured",
        )
    provided = x_rapidapi_proxy_secret or ""
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid proxy secret")
    plan = (x_rapidapi_subscription or "BASIC").upper()
    return _PLAN_TO_TIER.get(plan, Tier.FREE)


# ── Usage analytics logging ──────────────────────────────────────────
# One row per /v1 request for /admin/api-analytics, written
# fire-and-forget so logging can never break or slow a response.
# Privacy: buyer is a truncated SHA-256 of the RapidAPI username; the
# raw username, IP, query string, and headers are never stored. The
# category is recorded only when it is a valid category value, so no
# arbitrary caller text lands in the table. Rejected requests (bad
# proxy secret, fail-closed 503, rate-limit 429) are logged with
# tier="unauthorized" when auth itself failed, so probing is visible.

# Injectable for tests; signature matches db.record_public_api_usage.
usage_recorder: Callable[..., Awaitable[None]] = db.record_public_api_usage
_pending_usage_tasks: set[asyncio.Task] = set()

_STORY_PATH_RE = re.compile(r"^/v1/stories/[^/]+$")
_AUDIO_PATH_RE = re.compile(r"^/v1/stories/[^/]+/audio$")


def hash_buyer(username: Optional[str]) -> Optional[str]:
    """Truncated SHA-256 of the RapidAPI username, or None. Enough to
    count unique buyers and spot repeat callers, useless for recovering
    the username."""
    name = (username or "").strip()
    if not name:
        return None
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def _endpoint_label(path: str) -> str:
    if path == "/v1/brief":
        return "brief"
    if path == "/v1/stories":
        return "stories"
    if path == "/v1/digest":
        return "digest"
    if _AUDIO_PATH_RE.match(path):
        return "audio"
    if _STORY_PATH_RE.match(path):
        return "story"
    return "other"


def _tier_label(request: Request) -> str:
    """The caller's tier for logging, mirroring resolve_tier's trust
    rules without raising: the plan header counts only when the proxy
    secret matches (or anonymous dev mode is on). Anything else is
    "unauthorized", including the fail-closed unconfigured state."""
    expected = os.environ.get("RAPIDAPI_PROXY_SECRET", "")
    plan = (request.headers.get("x-rapidapi-subscription") or "BASIC").upper()
    if not expected:
        if os.environ.get("PUBLIC_API_ALLOW_ANONYMOUS") == "1":
            return _PLAN_TO_TIER.get(plan, Tier.FREE).value
        return "unauthorized"
    provided = request.headers.get("x-rapidapi-proxy-secret") or ""
    if not hmac.compare_digest(provided, expected):
        return "unauthorized"
    return _PLAN_TO_TIER.get(plan, Tier.FREE).value


async def _record_usage_safely(**fields: Any) -> None:
    try:
        await usage_recorder(**fields)
    except Exception as exc:  # logging must never break a response
        log.debug("Public API usage logging failed: %s", exc)


def _schedule_usage_log(request: Request, status_code: int, started: float) -> None:
    category = request.query_params.get("category")
    fields = {
        "endpoint": _endpoint_label(request.url.path),
        "tier": _tier_label(request),
        "status_code": status_code,
        "category": category if category in ALLOWED_CATEGORIES else None,
        "buyer_hash": hash_buyer(request.headers.get("x-rapidapi-user")),
        "response_ms": int(round((time.monotonic() - started) * 1000)),
    }
    try:
        task = asyncio.get_running_loop().create_task(
            _record_usage_safely(**fields)
        )
    except RuntimeError:
        return  # no running loop; nothing sensible to do
    # Keep a strong reference so the task is not garbage-collected
    # mid-write; it removes itself when done.
    _pending_usage_tasks.add(task)
    task.add_done_callback(_pending_usage_tasks.discard)


async def usage_logging_middleware(request: Request, call_next):
    """Log every /v1 request (installed in main.py, outermost, so
    rate-limit 429s and auth rejections are captured too). Non-/v1
    traffic passes through untouched."""
    if not request.url.path.startswith("/v1/"):
        return await call_next(request)
    started = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        _schedule_usage_log(request, 500, started)
        raise
    _schedule_usage_log(request, response.status_code, started)
    return response


# ── Data access (injectable for tests) ───────────────────────────────

async def _load_feed() -> list[dict[str, Any]]:
    return await db.get_stories_for_feed(published_since_days=WINDOW_DAYS)


async def _load_story(ref: str) -> Optional[dict[str, Any]]:
    return await db.get_story_by_ref(ref)


stories_loader: Callable[[], Awaitable[list[dict[str, Any]]]] = _load_feed
story_loader: Callable[[str], Awaitable[Optional[dict[str, Any]]]] = _load_story


# ── Serializer (allowlist only) ──────────────────────────────────────

def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _bullets(story: dict[str, Any]) -> list[str]:
    raw = story.get("body_bullets")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    if isinstance(raw, list):
        return [str(b) for b in raw if b]
    summary = story.get("summary") or ""
    return [summary] if summary else []


def _source_domain(source_url: Optional[str]) -> Optional[str]:
    if not source_url:
        return None
    host = urlparse(source_url).hostname or ""
    return host[4:] if host.startswith("www.") else (host or None)


def serialize_story(
    story: dict[str, Any],
    tier: Tier,
    *,
    sample_audio_id: Optional[str] = None,
) -> dict[str, Any]:
    """Project a story row onto the public allowlist for a tier.

    Free is text only (plus one sample story with audio). Paid tiers
    add the licensed image with credits and a stable audio link that
    redirects to a fresh presigned MP3, so buyers never cache a dead
    signed URL.
    """
    story_id = str(story.get("id"))
    has_audio = bool(story.get("tts_url"))
    audio_unlocked = has_audio and (
        tier is not Tier.FREE or story_id == sample_audio_id
    )
    paid = tier is not Tier.FREE
    return {
        "id": story_id,
        "display_title": story.get("display_title"),
        "summary": story.get("summary"),
        "body_bullets": _bullets(story),
        "one_liner": story.get("one_liner"),
        "category": story.get("category"),
        "published_at": _iso(story.get("published_at")),
        "stock_note": story.get("stock_note"),
        "media_url": story.get("media_url") if paid else None,
        "image_credit_name": story.get("image_credit_name") if paid else None,
        "image_credit_url": story.get("image_credit_url") if paid else None,
        "image_source": story.get("image_source") if paid else None,
        "audio_available": has_audio,
        "audio_url": f"/v1/stories/{story_id}/audio" if audio_unlocked else None,
        "source_url": story.get("source_url"),
        "source_domain": _source_domain(story.get("source_url")),
    }


def _sample_audio_id(stories: list[dict[str, Any]]) -> Optional[str]:
    """The newest story with audio; the free tier's one sample."""
    for story in stories:
        if story.get("tts_url"):
            return str(story.get("id"))
    return None


def _metadata(tier: Tier, total: int) -> dict[str, Any]:
    return {
        "tier": tier.value,
        "window_days": WINDOW_DAYS,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "totalCount": total,
        "attribution": "Stories are original CRRNT summaries. "
                       "Educational and general, not financial advice.",
    }


# ── Payload cache with ETag ──────────────────────────────────────────

_cache: dict[str, tuple[float, str, dict[str, Any]]] = {}
_cache_lock = asyncio.Lock()


def clear_cache() -> None:
    _cache.clear()


async def _cached_payload(
    key: str,
    build: Callable[[], Awaitable[dict[str, Any]]],
) -> tuple[str, dict[str, Any]]:
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1], hit[2]
    async with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1], hit[2]
        payload = await build()
        etag = '"' + hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()[:32] + '"'
        _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, etag, payload)
        return etag, payload


def _respond(request: Request, etag: str, payload: dict[str, Any]) -> JSONResponse:
    headers = {
        "ETag": etag,
        "Cache-Control": f"public, max-age={CACHE_TTL_SECONDS}",
    }
    if request.headers.get("if-none-match") == etag:
        return JSONResponse(status_code=304, content=None, headers=headers)
    return JSONResponse(content=payload, headers=headers)


# ── Endpoints ────────────────────────────────────────────────────────

def _brief_selection(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Today's brief: stories from the most recent day in the window.

    Shared by /v1/brief and /v1/digest so the digest is a daily brief
    (roughly 6-8 stories), never the whole 7-day window. A thin day
    (fewer than 3 fresh stories) falls back to the full window so the
    brief is still usable."""
    if not stories:
        return stories

    def _when(s: dict[str, Any]) -> Optional[datetime]:
        raw = s.get("published_at") or s.get("created_at")
        if isinstance(raw, datetime):
            return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        return None

    dated = [(s, _when(s)) for s in stories]
    newest = max((w for _, w in dated if w), default=None)
    if newest is None:
        return stories
    cutoff = newest - timedelta(hours=24)
    todays = [s for s, w in dated if w is None or w >= cutoff]
    return todays if len(todays) >= 3 else stories


@router.get("/brief", summary="Today's curated brief")
async def brief(
    request: Request,
    tier: Tier = Depends(resolve_tier),
) -> JSONResponse:
    """The most recent day's stories across all categories.

    Free returns the top 5, text only, with one sample story carrying
    audio. Paid tiers return the full brief with images and audio.
    """
    async def build() -> dict[str, Any]:
        stories = _brief_selection(await stories_loader())
        cap = TIER_CAPS[tier]["all"]
        sample_id = _sample_audio_id(stories)
        page = stories[:cap]
        return {
            **_metadata(tier, len(page)),
            "stories": [
                serialize_story(s, tier, sample_audio_id=sample_id) for s in page
            ],
        }

    etag, payload = await _cached_payload(f"brief:{tier.value}", build)
    return _respond(request, etag, payload)


@router.get("/stories", summary="Most recent stories, optionally by category")
async def stories(
    request: Request,
    category: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    tier: Tier = Depends(resolve_tier),
) -> JSONResponse:
    """Most recent stories in the current 7-day window.

    `limit` is clamped to the tier cap (Free 5; Pro/Business 20 per
    category, 50 across all categories). A category holds only as
    many stories as the window contains, which may be fewer than the
    limit on a given day.
    """
    if category is not None and category not in ALLOWED_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"Unknown category '{category}'")
    cap = TIER_CAPS[tier]["category" if category else "all"]
    applied = min(limit, cap)

    async def build() -> dict[str, Any]:
        rows = await stories_loader()
        sample_id = _sample_audio_id(rows)
        if category:
            rows = [s for s in rows if s.get("category") == category]
        page = rows[:applied]
        return {
            **_metadata(tier, len(page)),
            "category": category,
            "limit": applied,
            "stories": [
                serialize_story(s, tier, sample_audio_id=sample_id) for s in page
            ],
        }

    key = f"stories:{tier.value}:{category or 'all'}:{applied}"
    etag, payload = await _cached_payload(key, build)
    return _respond(request, etag, payload)


@router.get("/stories/{story_id}", summary="Single story")
async def story_detail(
    story_id: str,
    request: Request,
    tier: Tier = Depends(resolve_tier),
) -> JSONResponse:
    async def build() -> dict[str, Any]:
        story = await story_loader(story_id)
        if not story:
            raise HTTPException(status_code=404, detail="Story not found")
        sample_id = None
        if tier is Tier.FREE:
            sample_id = _sample_audio_id(await stories_loader())
        return {
            **_metadata(tier, 1),
            "story": serialize_story(story, tier, sample_audio_id=sample_id),
        }

    etag, payload = await _cached_payload(
        f"story:{tier.value}:{story_id}", build
    )
    return _respond(request, etag, payload)


@router.get("/stories/{story_id}/audio", summary="Story audio (redirect)")
async def story_audio(
    story_id: str,
    tier: Tier = Depends(resolve_tier),
) -> RedirectResponse:
    """Redirect to a fresh presigned MP3. Paid tiers, plus the free
    tier's one sample story."""
    story = await story_loader(story_id)
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")
    if tier is Tier.FREE:
        sample_id = _sample_audio_id(await stories_loader())
        if str(story.get("id")) != sample_id:
            raise HTTPException(
                status_code=403,
                detail="Audio is included on paid plans",
            )
    s3_key = story.get("tts_url")
    if not s3_key:
        raise HTTPException(status_code=404, detail="Audio not available for this story")
    url = audio_storage.presigned_audio_url(s3_key)
    if not url:
        raise HTTPException(status_code=503, detail="Audio storage temporarily unavailable")
    return RedirectResponse(url, headers={"Cache-Control": "private, max-age=300"})


def _format_digest(stories: list[dict[str, Any]], fmt: str) -> str:
    lines: list[str] = []
    if fmt == "email":
        lines.append("Subject: Your CRRNT daily brief")
        lines.append("")
    for s in stories:
        title = s.get("display_title") or ""
        one_liner = s.get("one_liner") or ""
        category = (s.get("category") or "").title()
        if fmt == "slack":
            lines.append(f"*{title}* ({category})")
        elif fmt == "discord":
            lines.append(f"**{title}** ({category})")
        else:
            lines.append(f"{title} ({category})")
        for bullet in s.get("body_bullets") or []:
            lines.append(f"- {bullet}")
        if one_liner:
            lines.append(f"Takeaway: {one_liner}")
        if s.get("source_url"):
            lines.append(f"Source: {s['source_domain']} {s['source_url']}")
        lines.append("")
    lines.append("Via CRRNT. Educational and general, not financial advice.")
    return "\n".join(lines).strip()


@router.get("/digest", summary="Pre-formatted daily digest (Business)")
async def digest(
    request: Request,
    format: str = Query(default="email"),
    tier: Tier = Depends(resolve_tier),
) -> JSONResponse:
    if format not in DIGEST_FORMATS:
        raise HTTPException(status_code=400, detail=f"Unknown format '{format}'")
    if tier is not Tier.BUSINESS:
        raise HTTPException(
            status_code=403,
            detail="Digest formats are included on the Business plan",
        )

    async def build() -> dict[str, Any]:
        # Same selection as /v1/brief: today's brief, not the whole
        # 7-day window (live testing caught the digest returning all
        # 43 window stories).
        rows = _brief_selection(await stories_loader())
        page = rows[: TIER_CAPS[tier]["all"]]
        serialized = [serialize_story(s, tier) for s in page]
        return {
            **_metadata(tier, len(serialized)),
            "format": format,
            "content": _format_digest(serialized, format),
            "stories": serialized,
        }

    etag, payload = await _cached_payload(f"digest:{format}", build)
    return _respond(request, etag, payload)
