"""Admin portal — Jinja2 HTML pages with HTTP Basic Auth.

Routes:
  GET  /admin                → redirect to /admin/dashboard
  GET  /admin/dashboard
  GET  /admin/stories
  GET  /admin/breaking
  GET  /admin/feedback
  GET  /admin/settings

Actions (POST, redirect back):
  POST /admin/ingest
  POST /admin/cleanup
  POST /admin/breaking/create
  POST /admin/breaking/{id}/dismiss
  POST /admin/breaking-style/save
  POST /admin/feedback/{id}/reviewed
  POST /admin/feedback/{id}/delete
  POST /admin/stories/{id}/delete
  POST /admin/settings/save
  POST /admin/news-sources/save

"""

from __future__ import annotations

import hashlib
import os
import secrets
import logging
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from services import app_settings, db, image_backfill, ingestion, ingest_config, log_buffer, metrics, rate_limit, rss, scheduler, unsplash_pool

log = logging.getLogger("crrnt.admin")

TEMPLATES_DIR = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(prefix="/admin", tags=["admin-portal"])
_basic = HTTPBasic(auto_error=False)

# The valid story categories, shared by the stories filter dropdown and the
# category edit control (and its validation). Kept in sync with ingestion's
# category set; "all" is a filter pseudo-value, never a stored category.
CATEGORIES = [
    "celebrity",
    "tech",
    "government",
    "sports",
    "business",
    "science",
    "entertainment",
    "world",
    "health",
]

# Wrong-password lockout: 10 failures per IP in 15 minutes blocks that IP
# until the oldest failure ages out. A successful login clears the count.
_failed_logins = rate_limit.SlidingWindowLimiter(limit=10, window=15 * 60.0)


# ── Auth ──────────────────────────────────────────────────────────────────────


def _verify_admin(
    request: Request,
    creds: Optional[HTTPBasicCredentials] = Depends(_basic),
) -> None:
    admin_user = os.environ.get("ADMIN_USERNAME", "admin")
    admin_pass = os.environ.get("ADMIN_PASSWORD", "")

    if not admin_pass:
        raise HTTPException(
            status_code=503,
            detail="Admin portal not configured (ADMIN_PASSWORD not set)",
        )

    if not creds:
        raise HTTPException(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="CRRNT Admin"'},
            detail="Authentication required",
        )

    ip = rate_limit.client_ip(request)
    retry_after = _failed_logins.retry_after(ip)
    if retry_after:
        log.warning("Admin login locked out for %s (%ss remaining)", ip, retry_after)
        raise HTTPException(
            status_code=429,
            headers={"Retry-After": str(retry_after)},
            detail=f"Too many failed logins. Try again in {retry_after} seconds.",
        )

    ok_user = secrets.compare_digest(creds.username.encode(), admin_user.encode())
    ok_pass = secrets.compare_digest(creds.password.encode(), admin_pass.encode())
    if ok_user and ok_pass:
        _failed_logins.reset(ip)
    else:
        _failed_logins.record(ip)
        log.warning("Failed admin login from %s", ip)
        raise HTTPException(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="CRRNT Admin"'},
            detail="Invalid credentials",
        )


# ── Helpers ───────────────────────────────────────────────────────────────────


async def _safe_db(coro, default):
    try:
        return await coro
    except Exception as exc:
        log.warning("Admin DB call failed: %s", exc)
        return default


def _ingestion_cfg() -> dict[str, Any]:
    per_cat = int(os.environ.get("INGESTION_PER_CATEGORY", "10"))
    return {"per_category": per_cat}


# ── Dashboard ─────────────────────────────────────────────────────────────────


@router.get("", response_class=RedirectResponse)
@router.get("/", response_class=RedirectResponse)
async def admin_root(_: None = Depends(_verify_admin)):
    return RedirectResponse(url="/admin/dashboard", status_code=302)


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, _: None = Depends(_verify_admin)):
    total_stories = await _safe_db(db.count_stories(), 0)
    install_stats = await _safe_db(
        db.install_totals(),
        {"total": 0, "today": 0, "last7": 0, "daily": []},
    )
    device_stats = await _safe_db(
        db.device_stats(), {"total": 0, "active7": 0, "active30": 0}
    )
    ingest_logs = await _safe_db(db.get_ingestion_logs(limit=5), [])
    breaking = await _safe_db(db.get_active_breaking_news(), None)
    ingest_status = ingestion.get_status()
    recent_logs = log_buffer.get_logs()
    scheduled_jobs = scheduler.get_job_status()

    return templates.TemplateResponse(
        request,
        "admin/dashboard.html",
        {
            "page": "dashboard",
            "total_stories": total_stories,
            "install_stats": install_stats,
            "device_stats": device_stats,
            "ingest_logs": ingest_logs,
            "breaking": breaking,
            "ingest_status": ingest_status,
            "recent_logs": recent_logs,
            "scheduled_jobs": scheduled_jobs,
        },
    )


# ── Stories ───────────────────────────────────────────────────────────────────


def _thumb_url(story: dict) -> Optional[str]:
    """Admin thumbnail URL for a story. A Pixabay photo lives at the
    story's permanent /image route, whose file is REPLACED when the
    photo changes — and that route's redirect is deliberately
    cacheable, so a browser can keep showing the old photo in the
    admin list after a re-pull. Appending a version tag derived from
    the photo's credit URL (the photo's identity — the same value
    the dedupe uses) makes the thumbnail address change exactly when
    the photo does, so the admin always displays the current image.
    The route ignores the query string. Other sources (direct
    Unsplash/manual URLs, which change WITH the photo) pass through
    unchanged."""
    url = story.get("media_url")
    if not url or story.get("image_source") != "pixabay":
        return url
    version = hashlib.md5(
        (story.get("image_credit_url") or "").encode()
    ).hexdigest()[:10]
    return f"{url}?v={version}"


@router.get("/stories", response_class=HTMLResponse)
async def admin_stories(
    request: Request,
    category: Optional[str] = None,
    _: None = Depends(_verify_admin),
):
    stories = await _safe_db(
        db.get_stories(category=category or None, limit=100),
        [],
    )
    total = await _safe_db(db.count_stories(), 0)
    view_counts = await _safe_db(db.story_view_counts(), {})
    for s in stories:
        s["thumb_url"] = _thumb_url(s)
        c = view_counts.get(str(s.get("id")), {})
        s["views"] = c.get("views", 0)
        s["plays"] = c.get("plays", 0)
        s["completions"] = c.get("completions", 0)
    return templates.TemplateResponse(
        request,
        "admin/stories.html",
        {
            "page": "stories",
            "stories": stories,
            "total": total,
            "filter_category": category or "",
            "categories": CATEGORIES,
        },
    )


@router.post("/stories/{story_id}/delete")
async def delete_story(story_id: str, _: None = Depends(_verify_admin)):
    await _safe_db(db.delete_story(story_id), None)
    return RedirectResponse(url="/admin/stories", status_code=302)


@router.post("/stories/{story_id}/category")
async def update_story_category(
    story_id: str,
    category: str = Form(...),
    _: None = Depends(_verify_admin),
):
    # Only accept known categories; anything else (e.g. a tampered form)
    # leaves the story unchanged rather than storing a bad value.
    if category in CATEGORIES:
        await _safe_db(db.update_story_category(story_id, category), None)
    return RedirectResponse(url="/admin/stories", status_code=302)


@router.post("/stories/{story_id}/image")
async def update_story_image(
    story_id: str,
    media_url: str = Form(""),
    image_credit_name: str = Form(""),
    image_credit_url: str = Form(""),
    _: None = Depends(_verify_admin),
):
    # Admin-set image: only http(s) URLs are stored (a tampered or
    # mistyped value leaves the story unchanged, same guard style as the
    # category route). Marked image_source='manual' so pool images stay
    # distinguishable from hand-set ones.
    url = media_url.strip()
    if url.startswith("https://") or url.startswith("http://"):
        await _safe_db(
            db.update_story_image(
                story_id,
                url,
                image_credit_name.strip() or None,
                image_credit_url.strip() or None,
                "manual",
            ),
            None,
        )
    return RedirectResponse(url="/admin/stories", status_code=302)


@router.post("/stories/{story_id}/image/remove")
async def remove_story_image(story_id: str, _: None = Depends(_verify_admin)):
    # Clearing the image is a designed state: with media_url NULL the app
    # falls back to its bundled category art, exactly as when the pool
    # has no photo at ingestion time.
    await _safe_db(db.update_story_image(story_id, None, None, None, None), None)
    return RedirectResponse(url="/admin/stories", status_code=302)


@router.post("/stories/{story_id}/image/swap")
async def swap_story_image(story_id: str, _: None = Depends(_verify_admin)):
    # One-click replacement with the story category's least-recently-used
    # Unsplash pool photo — the same pick + mark-used + download-trigger
    # sequence ingestion runs. An empty pool leaves the story unchanged.
    story = await _safe_db(db.get_story(story_id), None)
    if story:
        pool_img = await unsplash_pool.pick_for_story(story.get("category"))
        if pool_img:
            await _safe_db(
                db.update_story_image(
                    story_id,
                    pool_img["image_url"],
                    pool_img["photographer_name"],
                    pool_img["photographer_url"],
                    "unsplash",
                ),
                None,
            )
            await unsplash_pool.mark_used(pool_img["id"])
            await unsplash_pool.trigger_download(pool_img["download_location"])
    return RedirectResponse(url="/admin/stories", status_code=302)


@router.post("/stories/{story_id}/image/repull-pixabay")
async def repull_story_image(story_id: str, _: None = Depends(_verify_admin)):
    # One-click fresh Pixabay photo for this story, searched by the
    # story's subject (same derivation as ingestion/backfill) and
    # hosted in CRRNT storage. Photos already used by other stories —
    # and this story's current photo — are excluded, so the result is
    # always a different, unused image. No usable photo (or no
    # Pixabay key) leaves the story unchanged. Synchronous: one story
    # is a search + download + upload, a few seconds.
    story = await _safe_db(db.get_story(story_id), None)
    if story:
        await image_backfill.repull_story_image(story)
    return RedirectResponse(url="/admin/stories", status_code=302)


# ── Breaking news ─────────────────────────────────────────────────────────────


@router.get("/breaking", response_class=HTMLResponse)
async def admin_breaking(request: Request, _: None = Depends(_verify_admin)):
    active = await _safe_db(db.get_active_breaking_news(), None)
    recent = await _safe_db(db.get_recent_breaking_news(limit=10), [])
    breaking_style = await _safe_db(app_settings.get_breaking_style(), {"mode": "alternate", "last_hook": None})
    return templates.TemplateResponse(
        request,
        "admin/breaking.html",
        {
            "page": "breaking",
            "active": active,
            "recent": recent,
            "breaking_style": breaking_style,
        },
    )


@router.post("/breaking/create")
async def create_breaking(
    headline: str = Form(...),
    link: str = Form(""),
    ttl_hours: int = Form(6),
    _: None = Depends(_verify_admin),
):
    await _safe_db(db.insert_breaking_news(headline, link, ttl_hours), None)
    # Breaking push: best-effort, never blocks publishing the alert itself.
    try:
        from services import notifications

        await notifications.send_breaking_push(headline)
    except Exception as exc:
        log.warning("Breaking push failed: %s", exc)
    return RedirectResponse(url="/admin/breaking", status_code=302)


@router.post("/breaking/{record_id}/dismiss")
async def dismiss_breaking(record_id: str, _: None = Depends(_verify_admin)):
    await _safe_db(db.dismiss_breaking_news(record_id), None)
    return RedirectResponse(url="/admin/breaking", status_code=302)


# ── Beta feedback ─────────────────────────────────────────────────────────────


@router.get("/feedback", response_class=HTMLResponse)
async def admin_feedback(request: Request, _: None = Depends(_verify_admin)):
    items = await _safe_db(db.list_feedback(), [])
    return templates.TemplateResponse(
        request,
        "admin/feedback.html",
        {
            "page": "feedback",
            "items": items,
        },
    )


@router.post("/feedback/{feedback_id}/reviewed")
async def review_feedback(feedback_id: str, _: None = Depends(_verify_admin)):
    await _safe_db(db.mark_feedback_reviewed(feedback_id), None)
    return RedirectResponse(url="/admin/feedback", status_code=302)


@router.post("/feedback/{feedback_id}/delete")
async def delete_feedback(feedback_id: str, _: None = Depends(_verify_admin)):
    await _safe_db(db.delete_feedback(feedback_id), None)
    return RedirectResponse(url="/admin/feedback", status_code=302)


# ── Settings ──────────────────────────────────────────────────────────────────


@router.get("/settings", response_class=HTMLResponse)
async def admin_settings(request: Request, _: None = Depends(_verify_admin)):
    cfg = await ingest_config.get()
    feed_limits = await app_settings.get_feed_limits()
    story_expiry = await app_settings.get_story_expiry()
    admin_emails = await app_settings.get_admin_emails()
    schedule_times = await app_settings.get_schedule_times()
    breaking_style = await app_settings.get_breaking_style()
    feeds = await app_settings.get_rss_feeds()
    env_status = {
        "DATABASE_URL": bool(os.environ.get("DATABASE_URL")),
        "JWT_SECRET": bool(os.environ.get("JWT_SECRET")),
        "ANTHROPIC_API_KEY": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "XAI_API_KEY": bool(os.environ.get("XAI_API_KEY")),
        "FISH_AUDIO_API_KEY": bool(os.environ.get("FISH_AUDIO_API_KEY")),
        "ADMIN_PASSWORD": bool(os.environ.get("ADMIN_PASSWORD")),
        "RESEND_API_KEY": bool(os.environ.get("RESEND_API_KEY")),
        "SMTP_HOST": bool(os.environ.get("SMTP_HOST")),
        "SMTP_USER": bool(os.environ.get("SMTP_USER")),
        "SMTP_PASS": bool(os.environ.get("SMTP_PASS")),
        "UNSPLASH_ACCESS_KEY": bool(os.environ.get("UNSPLASH_ACCESS_KEY")),
        "PIXABAY_API_KEY": bool(os.environ.get("PIXABAY_API_KEY")),
        "S3_BUCKET": bool(os.environ.get("S3_BUCKET")),
        "S3_ENDPOINT": bool(os.environ.get("S3_ENDPOINT")),
        "S3_ACCESS_KEY_ID": bool(os.environ.get("S3_ACCESS_KEY_ID")),
        "S3_SECRET_ACCESS_KEY": bool(os.environ.get("S3_SECRET_ACCESS_KEY")),
        "S3_REGION": bool(os.environ.get("S3_REGION")),
    }
    system_info = [
        {"label": "Schedule", "value": "08:00 America/New_York (daily)"},
        {"label": "Cleanup", "value": "03:00 America/New_York (daily)"},
        {"label": "News source", "value": f"RSS ({sum(len(f) for f in feeds.values())} feeds)"},
    ]
    return templates.TemplateResponse(
        request,
        "admin/settings.html",
        {
            "page": "settings",
            "cfg": cfg,
            "feed_limits": feed_limits,
            "story_expiry": story_expiry,
            "admin_emails": admin_emails,
            "schedule_times": schedule_times,
            "breaking_style": breaking_style,
            "feeds": feeds,
            "sources_msg": request.query_params.get("sources_msg"),
            "sources_ok": request.query_params.get("sources_ok") == "1",
            "env_status": env_status,
            "system_info": system_info,
        },
    )


def _parse_ingest_config(form: dict) -> dict:
    """Parse submitted form data into an ingest_config dict."""
    try:
        multiplier = max(1, min(6, int(form.get("candidate_multiplier", 3))))
    except (TypeError, ValueError):
        multiplier = 3
    categories = {}
    for cat in ingest_config.ALL_CATEGORIES:
        enabled = form.get(f"cat_enabled_{cat}") == "1"
        try:
            count = max(1, min(10, int(form.get(f"cat_count_{cat}", 10))))
        except (TypeError, ValueError):
            count = 10
        categories[cat] = {"enabled": enabled, "count": count}
    image_source = form.get("image_source", "unsplash")
    if image_source not in ingest_config.IMAGE_SOURCES:
        image_source = "unsplash"
    return {
        "candidate_multiplier": multiplier,
        "categories": categories,
        "image_source": image_source,
    }


@router.post("/ingest-config/save")
async def save_ingest_config(request: Request, _: None = Depends(_verify_admin)):
    form = dict(await request.form())
    cfg = _parse_ingest_config(form)
    await ingest_config.save(cfg)
    return RedirectResponse(url="/admin/settings", status_code=302)


@router.post("/ingest-config/save-and-run")
async def save_and_run_ingest(request: Request, _: None = Depends(_verify_admin)):
    import asyncio
    form = dict(await request.form())
    cfg = _parse_ingest_config(form)
    await ingest_config.save(cfg)
    params = await ingest_config.get_run_params()
    asyncio.create_task(ingestion.run_ingestion(**params))
    return RedirectResponse(url="/admin/dashboard", status_code=302)


@router.post("/feed-limits/save")
async def save_feed_limits(request: Request, _: None = Depends(_verify_admin)):
    form = dict(await request.form())
    try:
        daily = max(1, min(100, int(form.get("daily_limit", 15))))
    except (TypeError, ValueError):
        daily = 15
    await app_settings.save_feed_limits(daily)
    return RedirectResponse(url="/admin/settings", status_code=302)


@router.post("/schedule/save")
async def save_schedule(request: Request, _: None = Depends(_verify_admin)):
    from services import scheduler as sched
    form = dict(await request.form())
    try:
        ih, im = map(int, form.get("ingest_time", "08:00").split(":"))
        ch, cm = map(int, form.get("cleanup_time", "03:00").split(":"))
        ih = max(0, min(23, ih)); im = max(0, min(59, im))
        ch = max(0, min(23, ch)); cm = max(0, min(59, cm))
    except (ValueError, AttributeError):
        ih, im, ch, cm = 8, 0, 3, 0
    await app_settings.save_schedule_times(ih, im, ch, cm)
    sched.reschedule(ih, im, ch, cm)
    return RedirectResponse(url="/admin/settings", status_code=302)


@router.post("/breaking-style/save")
async def save_breaking_style(request: Request, _: None = Depends(_verify_admin)):
    form = dict(await request.form())
    mode = form.get("breaking_style_mode", "alternate")
    if mode not in ("alternate", "stop", "extra"):
        mode = "alternate"
    await app_settings.save_breaking_style(mode)
    return RedirectResponse(url="/admin/settings", status_code=302)


@router.post("/admin-emails/save")
async def save_admin_emails(request: Request, _: None = Depends(_verify_admin)):
    form = dict(await request.form())
    raw = form.get("emails", "")
    emails = [e.strip() for e in raw.replace(",", "\n").splitlines() if e.strip()]
    await app_settings.save_admin_emails(emails)
    return RedirectResponse(url="/admin/settings", status_code=302)


def _sources_redirect(msg: Optional[str] = None, ok: bool = True) -> RedirectResponse:
    query = f"?{urlencode({'sources_msg': msg, 'sources_ok': int(ok)})}" if msg else ""
    return RedirectResponse(url=f"/admin/settings{query}#news-sources", status_code=302)


@router.post("/news-sources/save")
async def save_news_sources(request: Request, _: None = Depends(_verify_admin)):
    """One form drives the whole News Sources card, so toggles are always
    saved, plus at most one add or remove depending on which button was hit:
      feed_on=<cat>|<url>  checked toggle (unchecked feeds are disabled)
      remove=<cat>|<url>   a feed's Remove button
      add=<cat>            a category's Add button, with add_name_<cat> /
                           add_url_<cat> inputs
    """
    form = await request.form()
    feeds = await app_settings.get_rss_feeds()

    enabled = set(form.getlist("feed_on"))
    for cat, cat_feeds in feeds.items():
        for f in cat_feeds:
            f["enabled"] = f"{cat}|{f['url']}" in enabled

    msg: Optional[str] = None
    ok = True

    remove = form.get("remove")
    if remove and "|" in remove:
        cat, url = remove.split("|", 1)
        before = len(feeds.get(cat, []))
        feeds[cat] = [f for f in feeds.get(cat, []) if f["url"] != url]
        if len(feeds[cat]) < before:
            msg = f"Removed feed from {cat}."

    add_cat = form.get("add")
    if add_cat in feeds:
        url = (form.get(f"add_url_{add_cat}") or "").strip()
        name = (form.get(f"add_name_{add_cat}") or "").strip()
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
            msg, ok = "Enter a full feed URL starting with http:// or https://", False
        elif any(f["url"] == url for f in feeds[add_cat]):
            msg, ok = f"That feed is already in {add_cat}.", False
        else:
            check = await rss.check_feed(url)
            if not check["ok"]:
                msg, ok = f"Couldn't add feed: {check['error']}", False
            else:
                feeds[add_cat].append({"name": name or check["title"], "url": url, "enabled": True})
                msg = f"Added {name or check['title']} to {add_cat} ({check['entries']} stories in feed right now)."

    await app_settings.save_rss_feeds(feeds)
    return _sources_redirect(msg or "News sources saved.", ok)


@router.post("/story-expiry/save")
async def save_story_expiry(request: Request, _: None = Depends(_verify_admin)):
    form = dict(await request.form())
    try:
        days = max(1, min(90, int(form.get("expiry_days", 7))))
        extension_days = max(7, min(365, int(form.get("extension_days", 30))))
    except (TypeError, ValueError):
        days, extension_days = 7, 30
    await app_settings.save_story_expiry(days, extension_days)
    return RedirectResponse(url="/admin/settings", status_code=302)


# ── Service logs ──────────────────────────────────────────────────────────────


@router.get("/logs", response_class=HTMLResponse)
async def admin_logs(request: Request, _: None = Depends(_verify_admin)):
    return templates.TemplateResponse(
        request,
        "admin/logs.html",
        {
            "page": "logs",
            "logs": log_buffer.get_logs(),
        },
    )


# ── API usage ─────────────────────────────────────────────────────────────────


def _dashboard_links() -> list[dict]:
    return [
        {
            "name": "Anthropic (Claude)",
            "description": "Token usage, cost, rate limits for Claude enrichment",
            "url": os.environ.get(
                "ANTHROPIC_DASHBOARD_URL",
                "https://console.anthropic.com/settings/usage",
            ),
        },
        {
            "name": "Railway",
            "description": "Postgres database, deploys, and service usage/billing",
            "url": os.environ.get(
                "RAILWAY_DASHBOARD_URL",
                "https://railway.app/dashboard",
            ),
        },
        {
            "name": "xAI (Grok)",
            "description": "Grok API usage and X search quota",
            "url": os.environ.get(
                "XAI_DASHBOARD_URL", "https://console.x.ai/team/default/usage"
            ),
        },
        {
            "name": "Fish Audio (TTS)",
            "description": "TTS character usage and billing",
            "url": os.environ.get(
                "FISH_AUDIO_DASHBOARD_URL", "https://fish.audio/app/"
            ),
        },
    ]


# Rough, clearly-labeled cost estimate — not wired to real token/character
# counts (those aren't tracked per-call), so this is a ballpark only.
# Claude Haiku 4.5 ~$1/$5 per M input/output tokens; enrichment runs one
# pass per story (~1200 input + ~700 output tokens) unless X API sentiment
# is enabled (adds a second, smaller pass).
_CLAUDE_INPUT_TOKENS_PER_STORY = 1200
_CLAUDE_OUTPUT_TOKENS_PER_STORY = 700
_CLAUDE_INPUT_COST_PER_M = 1.00
_CLAUDE_OUTPUT_COST_PER_M = 5.00
# Fish Audio ~$15 per M characters; a full story script is ~600 characters.
_FISH_AUDIO_CHARS_PER_STORY = 600
_FISH_AUDIO_COST_PER_M_CHARS = 15.00
# Grok 4.6 sentiment pass (services/enrichment.py::enrich_story_tweets), only
# run for stories with a ticker/person/topic (not every enriched story) —
# $2/$6 per M input/output tokens under 200k context, plus $5 per 1000
# x_search tool calls. Observed live: ~11k-17k input tokens (mostly tool
# context, much of it cache-eligible on repeat runs), ~300-500 completion
# tokens, ~1000-1500 reasoning tokens (billed as output), and 1-8 x_search
# calls per story (averaging ~4) depending on how many searches Grok needs
# to find a confident read.
_GROK_INPUT_TOKENS_PER_STORY = 14000
_GROK_OUTPUT_TOKENS_PER_STORY = 1700
_GROK_INPUT_COST_PER_M = 2.00
_GROK_OUTPUT_COST_PER_M = 6.00
_GROK_SEARCH_CALLS_PER_STORY = 4
_GROK_SEARCH_COST_PER_CALL = 0.005
# Not every enriched story gets a Grok sentiment pass — enrich_all() skips
# Buzzfeed quizzes, stories with no ticker/people/topics, and (as of the
# world/health category exclusion) any story in a category where sentiment
# is predictable or low-value rather than genuinely controversial. This is a
# rough share, not an exact count (that per-story skip isn't logged anywhere).
_GROK_SHARE_OF_ENRICHED = 0.5


def _estimate_cost(totals: dict[str, int]) -> dict[str, Any]:
    enriched = totals.get("enriched", 0)
    tts = totals.get("tts_generated", 0)
    grok_stories = round(enriched * _GROK_SHARE_OF_ENRICHED)

    claude_cost = (
        enriched * _CLAUDE_INPUT_TOKENS_PER_STORY / 1_000_000 * _CLAUDE_INPUT_COST_PER_M
        + enriched * _CLAUDE_OUTPUT_TOKENS_PER_STORY / 1_000_000 * _CLAUDE_OUTPUT_COST_PER_M
    )
    fish_cost = tts * _FISH_AUDIO_CHARS_PER_STORY / 1_000_000 * _FISH_AUDIO_COST_PER_M_CHARS
    grok_cost = (
        grok_stories * _GROK_INPUT_TOKENS_PER_STORY / 1_000_000 * _GROK_INPUT_COST_PER_M
        + grok_stories * _GROK_OUTPUT_TOKENS_PER_STORY / 1_000_000 * _GROK_OUTPUT_COST_PER_M
        + grok_stories * _GROK_SEARCH_CALLS_PER_STORY * _GROK_SEARCH_COST_PER_CALL
    )

    return {
        "enriched": enriched,
        "tts": tts,
        "grok_stories": grok_stories,
        "claude_cost": round(claude_cost, 2),
        "fish_cost": round(fish_cost, 2),
        "grok_cost": round(grok_cost, 2),
        "total_cost": round(claude_cost + fish_cost + grok_cost, 2),
    }


@router.get("/usage", response_class=HTMLResponse)
async def admin_usage(request: Request, _: None = Depends(_verify_admin)):
    rows = metrics.get_all()
    total_calls = sum(r["calls"] for r in rows)
    total_errors = sum(r["errors"] for r in rows)
    error_rate = round(total_errors / total_calls * 100, 1) if total_calls else 0
    ingestion_totals = await _safe_db(
        db.get_ingestion_totals(),
        {"fetched": 0, "enriched": 0, "tts_generated": 0, "runs": 0},
    )
    cost_estimate = _estimate_cost(ingestion_totals)
    return templates.TemplateResponse(
        request,
        "admin/usage.html",
        {
            "page": "usage",
            "rows": rows,
            "total_calls": total_calls,
            "total_errors": total_errors,
            "error_rate": error_rate,
            "endpoints": len(rows),
            "dashboards": _dashboard_links(),
            "cost_estimate": cost_estimate,
        },
    )


@router.post("/usage/reset")
async def reset_usage(_: None = Depends(_verify_admin)):
    metrics.reset()
    return RedirectResponse(url="/admin/usage", status_code=302)


# ── Analytics (internal product analytics) ────────────────────────────────────


@router.get("/analytics", response_class=HTMLResponse)
async def admin_analytics(
    request: Request,
    range: str = "day",
    _: None = Depends(_verify_admin),
):
    if range not in ("hour", "day", "week", "month", "year"):
        range = "day"
    summary = await _safe_db(
        db.analytics_summary(),
        {
            "views_total": 0, "views_today": 0, "completions_total": 0,
            "completion_rate": 0, "events_total": 0, "users_today": 0,
            "users_7d": 0, "users_30d": 0, "internal_devices": 0,
        },
    )
    series = await _safe_db(db.analytics_series(range), [])
    # The series chart shows active users only — per-story view counts
    # live on the Stories page (owner's call, 2026-11-06).
    max_users = max((r["active_users"] for r in series), default=0)
    for r in series:
        r["bar_pct"] = round(r["active_users"] / max_users * 100) if max_users else 0
    top_stories = await _safe_db(db.analytics_top_stories(days=7, limit=15), [])
    devices = await _safe_db(db.analytics_devices(limit=50), [])
    api_summary = await _safe_db(
        db.public_api_usage_summary(), dict(_EMPTY_API_SUMMARY)
    )
    for d in devices:
        d["short_id"] = (d["device_id"] or "")[:8]
    return templates.TemplateResponse(
        request,
        "admin/analytics.html",
        {
            "page": "analytics",
            "range": range,
            "summary": summary,
            "series": series,
            "top_stories": top_stories,
            "devices": devices,
            "api_summary": api_summary,
        },
    )


# ── Public API analytics (/v1 usage) ──────────────────────────────────────────

_EMPTY_API_SUMMARY = {
    "requests_today": 0, "requests_7d": 0, "requests_30d": 0,
    "buyers_7d": 0, "buyers_30d": 0, "errors_30d": 0,
    "error_rate_30d": 0, "unauthorized_30d": 0, "avg_response_ms_7d": None,
}


@router.get("/api-analytics", response_class=HTMLResponse)
async def admin_api_analytics(
    request: Request, _: None = Depends(_verify_admin)
):
    """Usage of the public /v1 marketplace API: volume, unique buyers,
    errors (including unauthorized probes), tier/endpoint/category
    breakdowns, a 14-day series, and the last 20 requests. Renders an
    empty state cleanly before any traffic or before the table exists
    (the db layer self-heals the table; _safe_db covers DB outages)."""
    summary = await _safe_db(
        db.public_api_usage_summary(), dict(_EMPTY_API_SUMMARY)
    )
    series = await _safe_db(db.public_api_usage_series(days=14), [])
    max_requests = max((r["requests"] for r in series), default=0)
    for r in series:
        r["bar_pct"] = (
            round(r["requests"] / max_requests * 100) if max_requests else 0
        )
    breakdowns = await _safe_db(
        db.public_api_usage_breakdowns(days=30),
        {"by_tier": [], "by_endpoint": [], "by_category": []},
    )
    for rows in breakdowns.values():
        top = max((r["requests"] for r in rows), default=0)
        for r in rows:
            r["bar_pct"] = round(r["requests"] / top * 100) if top else 0
    recent = await _safe_db(db.public_api_usage_recent(limit=20), [])
    for r in recent:
        r["buyer_short"] = (r.get("buyer_hash") or "")[:8] or None
    return templates.TemplateResponse(
        request,
        "admin/api_analytics.html",
        {
            "page": "api-analytics",
            "summary": summary,
            "series": series,
            "breakdowns": breakdowns,
            "recent": recent,
        },
    )


@router.post("/analytics/devices/{device_id}/internal")
async def set_device_internal(
    device_id: str,
    request: Request,
    _: None = Depends(_verify_admin),
):
    form = await request.form()
    internal = (form.get("internal") or "") == "1"
    await _safe_db(db.set_device_internal(device_id, internal), None)
    return RedirectResponse(url="/admin/analytics", status_code=302)


@router.post("/analytics/devices/{device_id}/delete")
async def delete_device(
    device_id: str,
    _: None = Depends(_verify_admin),
):
    """Hard-delete a device and its analytics events (the template
    confirms first — this cannot be undone, unlike marking internal)."""
    await _safe_db(db.delete_device(device_id), None)
    return RedirectResponse(url="/admin/analytics", status_code=302)


# ── Ingestion actions ─────────────────────────────────────────────────────────


@router.post("/ingest")
async def trigger_ingest(_: None = Depends(_verify_admin)):
    import asyncio

    params = await ingest_config.get_run_params()
    asyncio.create_task(ingestion.run_ingestion(**params))
    return RedirectResponse(url="/admin/dashboard", status_code=302)


@router.post("/cleanup")
async def trigger_cleanup(_: None = Depends(_verify_admin)):
    import asyncio

    asyncio.create_task(ingestion.run_cleanup())
    return RedirectResponse(url="/admin/dashboard", status_code=302)


@router.post("/test-email")
async def test_email(_: None = Depends(_verify_admin)):
    from services import email_service
    await email_service.send_digest(
        stories=[
            {"title": "Test Story One", "category": "tech"},
            {"title": "Test Story Two", "category": "business"},
        ],
        cleanup={"deleted": 3, "extended": 1},
    )
    recipients = await app_settings.get_admin_emails()
    return {"sent_to": recipients, "note": "Check server logs if email did not arrive"}
