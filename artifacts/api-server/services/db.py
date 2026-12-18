"""Railway Postgres connection pool + typed helpers for all tables.

Replaces the old Supabase REST client. The backend is the only DB client —
there is no RLS layer — so every route is responsible for only ever passing
a user_id/story_id that the caller is actually allowed to touch (the JWT
'sub' claim, never a client-supplied id, for anything user-scoped).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import asyncpg

from services.slug import slugify, suffixed

log = logging.getLogger("crrnt.db")

_pool: Optional[asyncpg.Pool] = None


async def init_pool() -> None:
    global _pool
    if _pool is not None:
        return
    dsn = os.environ.get("DATABASE_URL", "")
    if not dsn:
        raise RuntimeError("DATABASE_URL must be set")
    _pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10)
    log.info("Postgres pool initialised")


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("DB pool not initialised — call init_pool() at startup")
    return _pool


_JSONB_COLUMNS = {"featured_posts", "body_bullets", "explainers"}


def _serialize(key: str, value: Any) -> Any:
    """asyncpg returns native datetime objects and raw JSON text for JSONB
    columns; the API/templates expect ISO strings and parsed JSON, matching
    the shape the old Supabase REST client returned."""
    if isinstance(value, datetime):
        return value.isoformat()
    if key in _JSONB_COLUMNS and isinstance(value, str):
        return json.loads(value)
    return value


def _row(r: Optional[asyncpg.Record]) -> Optional[dict[str, Any]]:
    if r is None:
        return None
    return {k: _serialize(k, v) for k, v in dict(r).items()}


def _rows(rs: list[asyncpg.Record]) -> list[dict[str, Any]]:
    return [_row(r) for r in rs]


# ── Stories ───────────────────────────────────────────────────────────────────

async def _slug_taken(conn: asyncpg.Connection, slug: str) -> bool:
    return bool(
        await conn.fetchval("SELECT 1 FROM stories WHERE slug = $1", slug)
    )


async def unique_slug(
    conn: asyncpg.Connection, base_slug: str
) -> str:
    """First free variant of base_slug: itself, then -2, -3, ..."""
    candidate = base_slug
    n = 2
    while await _slug_taken(conn, candidate):
        candidate = suffixed(base_slug, n)
        n += 1
    return candidate


async def insert_story(story: dict[str, Any]) -> dict[str, Any]:
    story = dict(story)
    if not story.get("slug"):
        # Public URLs use a short readable slug derived from the
        # display title (services/slug.py). Assigned here so every
        # insert path gets one; collisions take a numeric suffix.
        base_slug = slugify(story.get("display_title") or story.get("title")) or "story"
        async with get_pool().acquire() as conn:
            story["slug"] = await unique_slug(conn, base_slug)
    cols = list(story.keys())
    placeholders = ", ".join(f"${i+1}" for i in range(len(cols)))
    sql = (
        f"INSERT INTO stories ({', '.join(cols)}) VALUES ({placeholders}) RETURNING *"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, *story.values())
    return _row(r)


async def get_story(story_id: str) -> Optional[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM stories WHERE id = $1", story_id)
    return _row(r)


async def get_story_by_slug(slug: str) -> Optional[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM stories WHERE slug = $1", slug)
    return _row(r)


async def get_story_by_ref(ref: str) -> Optional[dict[str, Any]]:
    """Resolve a public story reference: a UUID or a slug.

    The UUID check comes first and matters: stories.id is a UUID
    column, so passing it a slug string would raise instead of
    missing. UUID links issued before slugs existed keep working.
    """
    import uuid

    try:
        uuid.UUID(ref)
    except (ValueError, AttributeError, TypeError):
        return await get_story_by_slug(ref)
    return await get_story(ref)


async def get_story_by_external_id(external_id: str) -> Optional[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(
            "SELECT * FROM stories WHERE external_id = $1", external_id
        )
    return _row(r)


async def delete_story(story_id: str) -> None:
    # ON DELETE CASCADE on saved_stories/story_personalizations handles those
    # child rows. Audio lives in S3, not Postgres — callers must delete the
    # S3 object separately (see services.ingestion.run_cleanup).
    async with get_pool().acquire() as conn:
        await conn.execute("DELETE FROM stories WHERE id = $1", story_id)


async def update_story_category(story_id: str, category: str) -> None:
    # Category is a CRRNT-side label, not source content, so editing it
    # needs no audio regeneration: the TTS script never mentions it.
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE stories SET category = $2 WHERE id = $1", story_id, category
        )


async def update_story_image(
    story_id: str,
    media_url: str | None,
    credit_name: str | None,
    credit_url: str | None,
    image_source: str | None,
) -> None:
    # The story image is a CRRNT-side asset (Unsplash pool or an admin-set
    # URL), never publisher content, so swapping or clearing it needs no
    # re-enrichment. A NULL media_url is a designed state: the app falls
    # back to its bundled category art (same as a pool miss at ingestion).
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE stories SET media_url = $2, image_credit_name = $3, "
            "image_credit_url = $4, image_source = $5 WHERE id = $1",
            story_id, media_url, credit_name, credit_url, image_source,
        )


async def get_used_pixabay_credit_urls() -> set[str]:
    """Pixabay photo-page URLs currently attached to stories. The
    image picker excludes these so one Pixabay photo never illustrates
    two stories in the feed."""
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(
            "SELECT DISTINCT image_credit_url FROM stories "
            "WHERE image_source = 'pixabay' AND image_credit_url IS NOT NULL"
        )
    return {r["image_credit_url"] for r in rs}


async def get_stories(
    *,
    category: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    conditions = []
    params: list[Any] = []
    if category:
        params.append(category)
        conditions.append(f"category = ${len(params)}")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.extend([limit, offset])
    sql = (
        f"SELECT * FROM stories {where} "
        f"ORDER BY published_at DESC LIMIT ${len(params)-1} OFFSET ${len(params)}"
    )
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, *params)
    return _rows(rs)


async def count_stories(*, category: Optional[str] = None) -> int:
    if category:
        sql = "SELECT COUNT(*) FROM stories WHERE category = $1"
        params = [category]
    else:
        sql = "SELECT COUNT(*) FROM stories"
        params = []
    async with get_pool().acquire() as conn:
        return await conn.fetchval(sql, *params) or 0


async def get_stories_for_feed(published_since_days: int = 7) -> list[dict[str, Any]]:
    """Return all non-expired stories from the past N days for feed scoring."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=published_since_days)
    sql = (
        "SELECT * FROM stories "
        "WHERE (published_at IS NULL OR published_at >= $1) AND (expires_at IS NULL OR expires_at > NOW()) "
        "ORDER BY published_at DESC LIMIT 200"
    )
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, cutoff)
    return _rows(rs)


# ── Saved stories ─────────────────────────────────────────────────────────────

async def save_story(user_id: str, story_id: str) -> dict[str, Any]:
    sql = (
        "INSERT INTO saved_stories (user_id, story_id) VALUES ($1, $2) "
        "ON CONFLICT (user_id, story_id) DO UPDATE SET saved_at = saved_stories.saved_at "
        "RETURNING *"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, user_id, story_id)
    return _row(r) or {}


async def unsave_story(user_id: str, story_id: str) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            "DELETE FROM saved_stories WHERE user_id = $1 AND story_id = $2",
            user_id, story_id,
        )


async def get_saved_stories(user_id: str) -> list[dict[str, Any]]:
    sql = (
        "SELECT s.*, ss.saved_at FROM saved_stories ss "
        "JOIN stories s ON s.id = ss.story_id "
        "WHERE ss.user_id = $1 ORDER BY ss.saved_at DESC"
    )
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, user_id)
    return _rows(rs)


async def saved_story_count(story_id: str) -> int:
    async with get_pool().acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM saved_stories WHERE story_id = $1", story_id
        ) or 0


async def count_saved_stories(user_id: str) -> int:
    async with get_pool().acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM saved_stories WHERE user_id = $1", user_id
        ) or 0


# ── Breaking news ──────────────────────────────────────────────────────────────

async def get_active_breaking_news() -> Optional[dict[str, Any]]:
    sql = (
        "SELECT * FROM breaking_news WHERE expires_at > NOW() "
        "ORDER BY created_at DESC LIMIT 1"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql)
    return _row(r)


async def insert_breaking_news(headline: str, link: str, ttl_hours: int = 6) -> dict[str, Any]:
    expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)
    sql = (
        "INSERT INTO breaking_news (headline, link, expires_at) "
        "VALUES ($1, $2, $3) RETURNING *"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, headline, link, expires_at)
    return _row(r)


async def dismiss_breaking_news(record_id: str) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute("DELETE FROM breaking_news WHERE id = $1", record_id)


async def get_recent_breaking_news(limit: int = 10) -> list[dict[str, Any]]:
    sql = "SELECT * FROM breaking_news ORDER BY created_at DESC LIMIT $1"
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, limit)
    return _rows(rs)


# ── Users ─────────────────────────────────────────────────────────────────────
# password_hash is never included in any function below except
# get_user_with_password_hash — that is the only place it should be read,
# and only to verify a login attempt. Every route response goes through one
# of the other getters so a hash can never leak into an API response.

_USER_PUBLIC_COLUMNS = (
    "id, email, created_at, notification_consent, onboarding_complete, email_verified"
)


async def get_user(user_id: str) -> Optional[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(
            f"SELECT {_USER_PUBLIC_COLUMNS} FROM users WHERE id = $1", user_id
        )
    return _row(r)


async def get_user_by_email(email: str) -> Optional[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(
            f"SELECT {_USER_PUBLIC_COLUMNS} FROM users WHERE email = $1", email
        )
    return _row(r)


async def get_user_with_password_hash(email: str) -> Optional[dict[str, Any]]:
    """Only for verifying a login attempt — never return this dict from a route."""
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM users WHERE email = $1", email)
    return _row(r)


async def create_user(email: str, password_hash: str) -> dict[str, Any]:
    sql = (
        f"INSERT INTO users (email, password_hash) VALUES ($1, $2) "
        f"RETURNING {_USER_PUBLIC_COLUMNS}"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, email, password_hash)
    return _row(r)


async def update_user(user_id: str, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
    if not fields:
        return await get_user(user_id)
    cols = list(fields.keys())
    set_clause = ", ".join(f"{c} = ${i+2}" for i, c in enumerate(cols))
    sql = f"UPDATE users SET {set_clause} WHERE id = $1 RETURNING {_USER_PUBLIC_COLUMNS}"
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, user_id, *fields.values())
    return _row(r)


async def list_users(limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    sql = f"SELECT {_USER_PUBLIC_COLUMNS} FROM users ORDER BY created_at DESC LIMIT $1 OFFSET $2"
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, limit, offset)
    return _rows(rs)


async def count_users() -> int:
    async with get_pool().acquire() as conn:
        return await conn.fetchval("SELECT COUNT(*) FROM users") or 0


async def delete_user_account(user_id: str) -> None:
    """Hard-delete a user and all associated data.

    Only deletes the row belonging to user_id — the caller must have already
    verified that user_id matches the authenticated requester's JWT sub claim.
    ON DELETE CASCADE handles saved_stories, user_preferences,
    story_personalizations, user_story_audio.
    """
    async with get_pool().acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", user_id)
    log.info("delete_user_account: completed for %s", user_id)


# ── User preferences ──────────────────────────────────────────────────────────

async def get_preferences(user_id: str) -> Optional[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(
            "SELECT * FROM user_preferences WHERE user_id = $1", user_id
        )
    return _row(r)


async def upsert_preferences(user_id: str, prefs: dict[str, Any]) -> dict[str, Any]:
    payload = {**prefs, "updated_at": datetime.now(timezone.utc)}
    cols = list(payload.keys())
    sql_cols = ", ".join(["user_id", *cols])
    placeholders = ", ".join(f"${i+2}" for i in range(len(cols)))
    update_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols)
    sql = (
        f"INSERT INTO user_preferences ({sql_cols}) "
        f"VALUES ($1, {placeholders}) "
        f"ON CONFLICT (user_id) DO UPDATE SET {update_clause} "
        f"RETURNING *"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, user_id, *payload.values())
    return _row(r) or payload


# ── App settings (persistent config) ─────────────────────────────────────────

async def get_app_setting(key: str) -> Optional[Any]:
    try:
        async with get_pool().acquire() as conn:
            r = await conn.fetchval(
                "SELECT value FROM app_settings WHERE key = $1", key
            )
        if r is None:
            return None
        import json
        return json.loads(r) if isinstance(r, str) else r
    except Exception as exc:
        log.warning("get_app_setting(%s) failed: %s", key, exc)
        return None


async def set_app_setting(key: str, value: Any) -> None:
    import json
    try:
        sql = (
            "INSERT INTO app_settings (key, value, updated_at) VALUES ($1, $2, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"
        )
        async with get_pool().acquire() as conn:
            await conn.execute(sql, key, json.dumps(value))
    except Exception as exc:
        log.warning("set_app_setting(%s) failed: %s", key, exc)


# ── Ingestion logs ─────────────────────────────────────────────────────────────

async def insert_ingestion_log(log_entry: dict[str, Any]) -> dict[str, Any]:
    cols = list(log_entry.keys())
    placeholders = ", ".join(f"${i+1}" for i in range(len(cols)))
    sql = f"INSERT INTO ingestion_logs ({', '.join(cols)}) VALUES ({placeholders}) RETURNING *"
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql, *log_entry.values())
    return _row(r)


async def get_ingestion_logs(limit: int = 10) -> list[dict[str, Any]]:
    sql = "SELECT * FROM ingestion_logs ORDER BY run_at DESC LIMIT $1"
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, limit)
    return _rows(rs)


async def get_ingestion_totals() -> dict[str, int]:
    """All-time sums across every ingestion_logs row, for cost estimation."""
    sql = (
        "SELECT COALESCE(SUM(stories_fetched), 0) AS fetched, "
        "COALESCE(SUM(stories_enriched), 0) AS enriched, "
        "COALESCE(SUM(tts_generated), 0) AS tts_generated, "
        "COUNT(*) AS runs "
        "FROM ingestion_logs"
    )
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(sql)
    return {
        "fetched": r["fetched"],
        "enriched": r["enriched"],
        "tts_generated": r["tts_generated"],
        "runs": r["runs"],
    }


# ── Story expiry cleanup ──────────────────────────────────────────────────────

async def get_expired_stories() -> list[dict[str, Any]]:
    sql = "SELECT id, tts_url FROM stories WHERE expires_at < NOW()"
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql)
    return _rows(rs)


async def extend_story_expiry(story_id: str, days: int = 30) -> None:
    new_expiry = datetime.now(timezone.utc) + timedelta(days=days)
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE stories SET expires_at = $2 WHERE id = $1", story_id, new_expiry
        )


# ── Story personalizations ─────────────────────────────────────────────────────

async def get_personalization(user_id: str, story_id: str) -> Optional[dict[str, Any]]:
    try:
        async with get_pool().acquire() as conn:
            r = await conn.fetchrow(
                "SELECT personalized_text FROM story_personalizations "
                "WHERE user_id = $1 AND story_id = $2",
                user_id, story_id,
            )
        return _row(r)
    except Exception:
        return None


async def store_personalization(user_id: str, story_id: str, text: str) -> None:
    sql = (
        "INSERT INTO story_personalizations (user_id, story_id, personalized_text) "
        "VALUES ($1, $2, $3) "
        "ON CONFLICT (user_id, story_id) DO UPDATE SET personalized_text = EXCLUDED.personalized_text"
    )
    async with get_pool().acquire() as conn:
        await conn.execute(sql, user_id, story_id, text)


# ── Story audio (S3 object key, generated once at ingestion) ──────────────────

async def update_story_tts_key(story_id: str, s3_key: str) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE stories SET tts_url = $2 WHERE id = $1", story_id, s3_key
        )


# ── Push tokens ─────────────────────────────────────────────────────────────────

async def get_push_tokens() -> list[str]:
    async with get_pool().acquire() as conn:
        rs = await conn.fetch("SELECT token FROM push_tokens")
    return [r["token"] for r in rs]


async def add_push_token(token: str) -> None:
    sql = "INSERT INTO push_tokens (token) VALUES ($1) ON CONFLICT (token) DO NOTHING"
    async with get_pool().acquire() as conn:
        await conn.execute(sql, token)


async def remove_push_token(token: str) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute("DELETE FROM push_tokens WHERE token = $1", token)


async def push_token_count() -> int:
    async with get_pool().acquire() as conn:
        return await conn.fetchval("SELECT COUNT(*) FROM push_tokens") or 0


# ── Anonymous metrics ─────────────────────────────────────────────────────────
# Privacy: install_counts is aggregate-only (one row per day per platform,
# no identifiers). devices is keyed by a random UUID generated on the
# device — never joined to accounts, names, emails, or IPs. Stale device
# rows are purged on every heartbeat write so retention is self-enforcing.


async def record_install(platform: str) -> None:
    sql = """INSERT INTO install_counts (day, platform, count)
             VALUES (CURRENT_DATE, $1, 1)
             ON CONFLICT (day, platform)
             DO UPDATE SET count = install_counts.count + 1"""
    async with get_pool().acquire() as conn:
        await conn.execute(sql, platform)


async def record_device(
    device_id: str, platform: str, app_version: str, internal: bool = False
) -> None:
    # is_internal is sticky-true: a device that has ever self-marked as the
    # owner's test device (or been marked in the admin portal) stays marked
    # until an admin unmarks it — a plain heartbeat must not clear the flag.
    sql = """INSERT INTO devices (device_id, platform, app_version, is_internal)
             VALUES ($1, $2, $3, $4)
             ON CONFLICT (device_id) DO UPDATE
               SET last_seen = NOW(),
                   platform = EXCLUDED.platform,
                   app_version = EXCLUDED.app_version,
                   is_internal = devices.is_internal OR EXCLUDED.is_internal"""
    async with get_pool().acquire() as conn:
        await conn.execute(sql, device_id, platform, app_version, internal)
        # Self-enforcing retention: drop devices silent for 90 days.
        await conn.execute(
            "DELETE FROM devices WHERE last_seen < NOW() - INTERVAL '90 days'"
        )
        # Analytics events age out with their devices and on their own
        # after 90 days. Guarded: until migration 005 has run on this
        # database the table does not exist, and a heartbeat must not
        # fail over a cleanup step — the failure is logged, not hidden.
        try:
            await conn.execute(
                "DELETE FROM analytics_events WHERE device_id NOT IN "
                "(SELECT device_id FROM devices)"
            )
            await conn.execute(
                "DELETE FROM analytics_events "
                "WHERE created_at < NOW() - INTERVAL '90 days'"
            )
        except Exception as exc:
            log.warning("Analytics events purge skipped: %s", exc)


async def install_totals() -> dict:
    """Aggregate install counts: totals plus per-day rows (14 days) with a
    per-platform split, for the admin dashboard. No device data involved."""
    async with get_pool().acquire() as conn:
        total = await conn.fetchval("SELECT COALESCE(SUM(count), 0) FROM install_counts") or 0
        today = (
            await conn.fetchval(
                "SELECT COALESCE(SUM(count), 0) FROM install_counts WHERE day = CURRENT_DATE"
            )
            or 0
        )
        last7 = (
            await conn.fetchval(
                "SELECT COALESCE(SUM(count), 0) FROM install_counts "
                "WHERE day >= CURRENT_DATE - 6"
            )
            or 0
        )
        rows = await conn.fetch(
            "SELECT day, platform, count FROM install_counts "
            "ORDER BY day DESC, platform"
        )
    daily: dict[str, dict] = {}
    for r in rows:
        day = str(r["day"])
        entry = daily.setdefault(day, {"day": day, "total": 0, "ios": 0, "android": 0, "web": 0})
        entry["total"] += r["count"]
        if r["platform"] in ("ios", "android", "web"):
            entry[r["platform"]] += r["count"]
    return {
        "total": total,
        "today": today,
        "last7": last7,
        "daily": sorted(daily.values(), key=lambda d: d["day"], reverse=True)[:14],
    }


async def device_stats() -> dict:
    """Retention snapshot from the anonymous device table: total devices
    ever seen (within the 90-day retention window) plus devices active in
    the last 7 / 30 days."""
    async with get_pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM devices") or 0
        active7 = (
            await conn.fetchval(
                "SELECT COUNT(*) FROM devices WHERE last_seen >= NOW() - INTERVAL '7 days'"
            )
            or 0
        )
        active30 = (
            await conn.fetchval(
                "SELECT COUNT(*) FROM devices WHERE last_seen >= NOW() - INTERVAL '30 days'"
            )
            or 0
        )
    return {"total": total, "active7": active7, "active30": active30}


# ── Internal product analytics ────────────────────────────────────────────────
# Product events (story views, completions, saves, screen views…) stored in
# CRRNT's own database — the PostHog replacement. Rows are keyed only by the
# anonymous device UUID. Headline aggregates EXCLUDE devices marked
# is_internal (the owner's test devices, which previously inflated every
# count); the device list shows every device so they can be spotted and
# marked. All bucketing is in America/New_York, the app's home timezone.

_INTERNAL_FILTER = (
    "NOT EXISTS (SELECT 1 FROM devices d "
    "WHERE d.device_id = e.device_id AND d.is_internal)"
)


async def record_event(
    device_id: str,
    event: str,
    story_id: str | None,
    category: str | None,
    platform: str,
    app_version: str,
    internal: bool = False,
) -> None:
    """Store one product event and keep the device row fresh (last_seen,
    plus the sticky is_internal flag when the device self-marks)."""
    async with get_pool().acquire() as conn:
        await conn.execute(
            """INSERT INTO devices (device_id, platform, app_version, is_internal)
               VALUES ($1, $2, $3, $4)
               ON CONFLICT (device_id) DO UPDATE
                 SET last_seen = NOW(),
                     platform = EXCLUDED.platform,
                     app_version = EXCLUDED.app_version,
                     is_internal = devices.is_internal OR EXCLUDED.is_internal""",
            device_id, platform, app_version, internal,
        )
        await conn.execute(
            """INSERT INTO analytics_events
                 (device_id, event, story_id, category, platform, app_version)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            device_id, event, story_id, category, platform, app_version,
        )


async def analytics_summary() -> dict:
    """Headline numbers for the admin Analytics page, internal devices
    excluded: story views and completions (all time + today), unique
    active devices (today / 7d / 30d, from events), total events."""
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            f"""SELECT
                  COUNT(*) FILTER (WHERE e.event = 'story_opened') AS views_total,
                  COUNT(*) FILTER (WHERE e.event = 'story_opened'
                    AND (e.created_at AT TIME ZONE 'America/New_York')::date
                      = (NOW() AT TIME ZONE 'America/New_York')::date) AS views_today,
                  COUNT(*) FILTER (WHERE e.event = 'story_completed') AS completions_total,
                  COUNT(*) AS events_total,
                  COUNT(DISTINCT e.device_id) FILTER (WHERE
                    (e.created_at AT TIME ZONE 'America/New_York')::date
                      = (NOW() AT TIME ZONE 'America/New_York')::date) AS users_today,
                  COUNT(DISTINCT e.device_id) FILTER (WHERE
                    e.created_at >= NOW() - INTERVAL '7 days') AS users_7d,
                  COUNT(DISTINCT e.device_id) FILTER (WHERE
                    e.created_at >= NOW() - INTERVAL '30 days') AS users_30d
                FROM analytics_events e
                WHERE {_INTERNAL_FILTER}"""
        )
        internal_devices = (
            await conn.fetchval("SELECT COUNT(*) FROM devices WHERE is_internal") or 0
        )
    views_total = row["views_total"] or 0
    completions_total = row["completions_total"] or 0
    return {
        "views_total": views_total,
        "views_today": row["views_today"] or 0,
        "completions_total": completions_total,
        "completion_rate": (
            round(completions_total / views_total * 100, 1) if views_total else 0
        ),
        "events_total": row["events_total"] or 0,
        "users_today": row["users_today"] or 0,
        "users_7d": row["users_7d"] or 0,
        "users_30d": row["users_30d"] or 0,
        "internal_devices": internal_devices,
    }


# granularity → (date_trunc unit, spine span, bucket count, label format)
_SERIES_SPECS = {
    "hour": ("hour", "23 hours", 24, "HH24:00"),
    "day": ("day", "29 days", 30, "Mon DD"),
    "week": ("week", "11 weeks", 12, "Mon DD"),
    "month": ("month", "11 months", 12, "Mon YYYY"),
    "year": ("year", "4 years", 5, "YYYY"),
}


async def analytics_series(granularity: str) -> list[dict]:
    """Story views + active devices per time bucket, oldest first, with
    empty buckets zero-filled. Internal devices excluded."""
    unit, span, _count, label_fmt = _SERIES_SPECS[granularity]
    sql = f"""
        WITH spine AS (
          SELECT generate_series(
            date_trunc('{unit}', NOW() AT TIME ZONE 'America/New_York')
              - INTERVAL '{span}',
            date_trunc('{unit}', NOW() AT TIME ZONE 'America/New_York'),
            INTERVAL '1 {unit}'
          ) AS bucket
        )
        SELECT
          to_char(s.bucket, '{label_fmt}') AS label,
          COUNT(e.id) FILTER (WHERE e.event = 'story_opened') AS story_views,
          COUNT(DISTINCT e.device_id) AS active_users,
          COUNT(e.id) AS events
        FROM spine s
        LEFT JOIN analytics_events e
          ON date_trunc('{unit}', e.created_at AT TIME ZONE 'America/New_York')
             = s.bucket
         AND {_INTERNAL_FILTER}
        GROUP BY s.bucket
        ORDER BY s.bucket
    """
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(sql)
    return [
        {
            "label": r["label"],
            "story_views": r["story_views"] or 0,
            "active_users": r["active_users"] or 0,
            "events": r["events"] or 0,
        }
        for r in rows
    ]


async def story_view_counts() -> dict[str, dict[str, int]]:
    """Per-story view, play and completion counts for the admin Stories list —
    the owner wants the numbers next to the stories she manages rather
    than only in a chart. Same internal-device exclusion as the headline
    analytics. Keyed by story_id (TEXT, matching analytics_events)."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT e.story_id,
                       COUNT(*) FILTER (WHERE e.event = 'story_opened') AS views,
                       COUNT(*) FILTER (WHERE e.event = 'story_played') AS plays,
                       COUNT(*) FILTER (WHERE e.event = 'story_completed') AS completions
                FROM analytics_events e
                WHERE e.story_id IS NOT NULL AND {_INTERNAL_FILTER}
                GROUP BY e.story_id"""
        )
    return {
        r["story_id"]: {
            "views": r["views"],
            "plays": r["plays"],
            "completions": r["completions"],
        }
        for r in rows
    }


async def analytics_top_stories(days: int = 7, limit: int = 15) -> list[dict]:
    """Most-viewed stories in the window: views, completions, unique
    readers. Internal devices excluded. Stories that have expired out of
    the 7-day feed still appear (title resolved when the row still
    exists; otherwise the story id stands alone)."""
    sql = f"""
        SELECT
          e.story_id,
          COALESCE(s.display_title, s.title) AS title,
          s.category AS story_category,
          COUNT(*) FILTER (WHERE e.event = 'story_opened') AS views,
          COUNT(*) FILTER (WHERE e.event = 'story_completed') AS completions,
          COUNT(DISTINCT e.device_id) FILTER
            (WHERE e.event = 'story_opened') AS readers
        FROM analytics_events e
        LEFT JOIN stories s ON s.id::text = e.story_id
        WHERE e.story_id IS NOT NULL
          AND e.created_at >= NOW() - INTERVAL '{int(days)} days'
          AND {_INTERNAL_FILTER}
        GROUP BY e.story_id, s.display_title, s.title, s.category
        HAVING COUNT(*) FILTER (WHERE e.event = 'story_opened') > 0
        ORDER BY views DESC
        LIMIT {int(limit)}
    """
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(sql)
    return [dict(r) for r in rows]


async def analytics_devices(limit: int = 50) -> list[dict]:
    """Every known device with its activity, newest activity first —
    internal devices included and flagged, so the owner can spot their
    own test devices and mark any that are unmarked."""
    sql = """
        SELECT
          d.device_id, d.platform, d.app_version, d.is_internal,
          d.first_seen, d.last_seen,
          COUNT(e.id) AS events,
          COUNT(e.id) FILTER (WHERE e.event = 'story_opened') AS story_views
        FROM devices d
        LEFT JOIN analytics_events e ON e.device_id = d.device_id
        GROUP BY d.device_id
        ORDER BY d.last_seen DESC
        LIMIT $1
    """
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(sql, limit)
    return [dict(r) for r in rows]


async def set_device_internal(device_id: str, internal: bool) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE devices SET is_internal = $2 WHERE device_id = $1",
            device_id, internal,
        )


async def delete_device(device_id: str) -> None:
    """Remove a device and ALL of its analytics events (owner-requested
    from the Analytics page). Unlike marking internal — which keeps the
    events and only excludes them from counts — this is a hard delete:
    the device's history stops existing, so headline counts recompute
    without it. If the same physical device uses the app again it
    re-registers as a brand-new device with no history; that is
    inherent to the anonymous-UUID design. Events carry no foreign key,
    so both tables are cleaned explicitly, in one transaction."""
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM analytics_events WHERE device_id = $1", device_id,
            )
            await conn.execute(
                "DELETE FROM devices WHERE device_id = $1", device_id,
            )


# ── Password reset tokens ──────────────────────────────────────────────────────

async def create_password_reset_token(user_id: str, token: str, ttl: timedelta) -> None:
    expires_at = datetime.now(timezone.utc) + ttl
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            # Invalidate any outstanding tokens for this user first.
            await conn.execute(
                "DELETE FROM password_reset_tokens WHERE user_id = $1", user_id
            )
            await conn.execute(
                "INSERT INTO password_reset_tokens (token, user_id, expires_at) "
                "VALUES ($1, $2, $3)",
                token, user_id, expires_at,
            )


async def consume_password_reset_token(token: str) -> Optional[str]:
    """Mark the token used and return its user_id, or None if invalid/expired/used."""
    sql = (
        "UPDATE password_reset_tokens SET used_at = NOW() "
        "WHERE token = $1 AND used_at IS NULL AND expires_at > NOW() "
        "RETURNING user_id"
    )
    async with get_pool().acquire() as conn:
        return await conn.fetchval(sql, token)


# ── Beta feedback ─────────────────────────────────────────────────────────────
async def insert_feedback(message: str, platform: str | None, app_version: str | None) -> dict[str, Any]:
    sql = (
        "INSERT INTO beta_feedback (message, platform, app_version) "
        "VALUES ($1, $2, $3) RETURNING *"
    )
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(sql, message, platform, app_version)
    return _row(row) or {}


async def list_feedback(limit: int = 100) -> list[dict[str, Any]]:
    sql = "SELECT * FROM beta_feedback ORDER BY created_at DESC LIMIT $1"
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, limit)
    return _rows(rs)


async def get_unemailed_feedback() -> list[dict[str, Any]]:
    sql = "SELECT * FROM beta_feedback WHERE emailed_at IS NULL ORDER BY created_at ASC"
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql)
    return _rows(rs)


async def mark_feedback_emailed(ids: list[str]) -> None:
    if not ids:
        return
    sql = "UPDATE beta_feedback SET emailed_at = NOW() WHERE id = ANY($1::uuid[])"
    async with get_pool().acquire() as conn:
        await conn.execute(sql, ids)


async def mark_feedback_reviewed(feedback_id: str) -> None:
    sql = "UPDATE beta_feedback SET reviewed_at = NOW() WHERE id = $1::uuid"
    async with get_pool().acquire() as conn:
        await conn.execute(sql, feedback_id)


async def delete_feedback(feedback_id: str) -> None:
    sql = "DELETE FROM beta_feedback WHERE id = $1::uuid"
    async with get_pool().acquire() as conn:
        await conn.execute(sql, feedback_id)


# ── Notifications ─────────────────────────────────────────────────────────────
async def get_recently_inserted_stories(cutoff, limit: int = 50) -> list[dict[str, Any]]:
    """Stories inserted (created_at) after `cutoff`, newest-published first —
    the feed's own order, so stories[0] is the Morning Edition's top story."""
    sql = (
        "SELECT * FROM stories WHERE created_at >= $1 "
        "ORDER BY published_at DESC NULLS LAST LIMIT $2"
    )
    async with get_pool().acquire() as conn:
        rs = await conn.fetch(sql, cutoff, limit)
    return _rows(rs)


# ── Public /v1 API usage analytics ────────────────────────────────────────────
# One row per /v1 request, written fire-and-forget by
# routes/public_api.py::usage_logging_middleware and read back only through
# the admin portal's Public API page. Privacy: the buyer is a truncated
# SHA-256 hash of the RapidAPI username, never the raw username; IPs, query
# strings, and headers are never stored. Rejected requests (bad proxy
# secret, fail-closed 503) are logged with tier='unauthorized' so probing
# is visible. Retention: rows older than 90 days are purged by the daily
# cleanup (services/ingestion.py::run_cleanup).
#
# The table self-heals: CREATE TABLE IF NOT EXISTS runs once per process
# before the first read/write, so no manual migration step is needed in
# prod. migrations/008_public_api_usage.sql + schema.sql carry the same DDL
# for the record.

_PUBLIC_API_USAGE_DDL = """
CREATE TABLE IF NOT EXISTS public_api_usage (
  id BIGSERIAL PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  endpoint TEXT NOT NULL,
  tier TEXT NOT NULL,
  status_code INTEGER NOT NULL,
  category TEXT,
  buyer_hash TEXT,
  response_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_public_api_usage_created
  ON public_api_usage(created_at);
"""

_public_api_usage_ready = False
_public_api_usage_lock = asyncio.Lock()


async def _ensure_public_api_usage_table(conn) -> None:
    """Create public_api_usage on first use in this process (guarded).

    The flag is set only on success, so a transient DB failure retries on
    the next request instead of disabling logging until restart."""
    global _public_api_usage_ready
    if _public_api_usage_ready:
        return
    async with _public_api_usage_lock:
        if _public_api_usage_ready:
            return
        await conn.execute(_PUBLIC_API_USAGE_DDL)
        _public_api_usage_ready = True


async def record_public_api_usage(
    endpoint: str,
    tier: str,
    status_code: int,
    category: str | None = None,
    buyer_hash: str | None = None,
    response_ms: int | None = None,
) -> None:
    """Store one /v1 request. Callers treat this as best-effort: the
    middleware fires it as a background task and swallows failures."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_usage_table(conn)
        await conn.execute(
            """INSERT INTO public_api_usage
                 (endpoint, tier, status_code, category, buyer_hash,
                  response_ms)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            endpoint, tier, status_code, category, buyer_hash, response_ms,
        )


async def purge_public_api_usage(days: int = 90) -> int:
    """Delete usage rows older than `days` (90-day retention). Returns the
    number of rows removed. Safe before the table exists: the self-heal
    creates it empty and the purge removes nothing."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_usage_table(conn)
        result = await conn.execute(
            "DELETE FROM public_api_usage "
            "WHERE created_at < NOW() - ($1 || ' days')::interval",
            str(int(days)),
        )
    # asyncpg returns e.g. "DELETE 42".
    try:
        return int(str(result).rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return 0


# ── Public /v1 summarize monthly caps ────────────────────────────────────────
# POST /v1/summarize costs real model tokens per call, so each buyer has
# a monthly cap by tier (Free 5, Pro 300, Business 1500), enforced here
# with an atomic reserve-before-call: the counter increments only when
# it is below the cap, and the endpoint releases the slot if generation
# fails, so a failed summary never counts. Only the hashed buyer ID,
# month (YYYY-MM, America/New_York), and count are stored; submitted
# text and generated summaries are never persisted anywhere.
# Self-healing DDL like public_api_usage above;
# migrations/009_public_api_summarize_usage.sql + schema.sql mirror it.

_PUBLIC_API_SUMMARIZE_DDL = """
CREATE TABLE IF NOT EXISTS public_api_summarize_usage (
  buyer_hash TEXT NOT NULL,
  month TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (buyer_hash, month)
);
"""

_public_api_summarize_ready = False
_public_api_summarize_lock = asyncio.Lock()


async def _ensure_public_api_summarize_table(conn) -> None:
    global _public_api_summarize_ready
    if _public_api_summarize_ready:
        return
    async with _public_api_summarize_lock:
        if _public_api_summarize_ready:
            return
        await conn.execute(_PUBLIC_API_SUMMARIZE_DDL)
        _public_api_summarize_ready = True


async def reserve_summarize_slot(
    buyer_hash: str, month: str, cap: int
) -> int | None:
    """Atomically take one summarize slot for this buyer/month.

    Returns the new used count, or None when the cap is already
    reached (nothing incremented). The single upsert with a WHERE on
    the conflict update is what makes concurrent requests safe: two
    calls racing for the last slot cannot both pass."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_summarize_table(conn)
        row = await conn.fetchrow(
            """INSERT INTO public_api_summarize_usage
                 (buyer_hash, month, count, updated_at)
               VALUES ($1, $2, 1, NOW())
               ON CONFLICT (buyer_hash, month) DO UPDATE
                 SET count = public_api_summarize_usage.count + 1,
                     updated_at = NOW()
                 WHERE public_api_summarize_usage.count < $3
               RETURNING count""",
            buyer_hash, month, cap,
        )
    return int(row["count"]) if row else None


async def release_summarize_slot(buyer_hash: str, month: str) -> None:
    """Give back a reserved slot after a failed summary. Floors at 0
    so a double release can never mint extra summaries."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_summarize_table(conn)
        await conn.execute(
            """UPDATE public_api_summarize_usage
               SET count = GREATEST(count - 1, 0), updated_at = NOW()
               WHERE buyer_hash = $1 AND month = $2""",
            buyer_hash, month,
        )


async def get_summarize_usage(buyer_hash: str, month: str) -> int:
    """Current used count for this buyer/month (0 when no row yet)."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_summarize_table(conn)
        row = await conn.fetchrow(
            """SELECT count FROM public_api_summarize_usage
               WHERE buyer_hash = $1 AND month = $2""",
            buyer_hash, month,
        )
    return int(row["count"]) if row else 0


async def public_api_usage_summary() -> dict:
    """Headline numbers for /admin/api-analytics. "Today" is the
    America/New_York calendar day; 7d/30d are rolling windows, matching
    analytics_summary. Error rate is over the last 30 days (status >= 400,
    which includes unauthorized probes)."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_usage_table(conn)
        row = await conn.fetchrow(
            """SELECT
                 COUNT(*) FILTER (WHERE
                   (created_at AT TIME ZONE 'America/New_York')::date
                     = (NOW() AT TIME ZONE 'America/New_York')::date)
                   AS requests_today,
                 COUNT(*) FILTER (WHERE
                   created_at >= NOW() - INTERVAL '7 days')
                   AS requests_7d,
                 COUNT(*) FILTER (WHERE
                   created_at >= NOW() - INTERVAL '30 days')
                   AS requests_30d,
                 COUNT(DISTINCT buyer_hash) FILTER (WHERE
                   buyer_hash IS NOT NULL
                   AND created_at >= NOW() - INTERVAL '7 days')
                   AS buyers_7d,
                 COUNT(DISTINCT buyer_hash) FILTER (WHERE
                   buyer_hash IS NOT NULL
                   AND created_at >= NOW() - INTERVAL '30 days')
                   AS buyers_30d,
                 COUNT(*) FILTER (WHERE
                   status_code >= 400
                   AND created_at >= NOW() - INTERVAL '30 days')
                   AS errors_30d,
                 COUNT(*) FILTER (WHERE
                   tier = 'unauthorized'
                   AND created_at >= NOW() - INTERVAL '30 days')
                   AS unauthorized_30d,
                 ROUND(AVG(response_ms) FILTER (WHERE
                   created_at >= NOW() - INTERVAL '7 days'))::int
                   AS avg_response_ms_7d
               FROM public_api_usage"""
        )
    requests_30d = (row["requests_30d"] or 0) if row else 0
    errors_30d = (row["errors_30d"] or 0) if row else 0
    return {
        "requests_today": (row["requests_today"] or 0) if row else 0,
        "requests_7d": (row["requests_7d"] or 0) if row else 0,
        "requests_30d": requests_30d,
        "buyers_7d": (row["buyers_7d"] or 0) if row else 0,
        "buyers_30d": (row["buyers_30d"] or 0) if row else 0,
        "errors_30d": errors_30d,
        "error_rate_30d": (
            round(errors_30d / requests_30d * 100, 1) if requests_30d else 0
        ),
        "unauthorized_30d": (row["unauthorized_30d"] or 0) if row else 0,
        "avg_response_ms_7d": (row["avg_response_ms_7d"] if row else None),
    }


async def public_api_usage_series(days: int = 14) -> list[dict]:
    """Requests per America/New_York calendar day, oldest first, empty
    days zero-filled (same spine pattern as analytics_series)."""
    days = max(1, min(int(days), 90))
    sql = f"""
        WITH spine AS (
          SELECT generate_series(
            date_trunc('day', NOW() AT TIME ZONE 'America/New_York')
              - INTERVAL '{days - 1} days',
            date_trunc('day', NOW() AT TIME ZONE 'America/New_York'),
            INTERVAL '1 day'
          ) AS bucket
        )
        SELECT
          to_char(s.bucket, 'Mon DD') AS label,
          COUNT(u.id) AS requests,
          COUNT(u.id) FILTER (WHERE u.status_code >= 400) AS errors,
          COUNT(DISTINCT u.buyer_hash) AS buyers
        FROM spine s
        LEFT JOIN public_api_usage u
          ON date_trunc('day', u.created_at AT TIME ZONE 'America/New_York')
             = s.bucket
        GROUP BY s.bucket
        ORDER BY s.bucket
    """
    async with get_pool().acquire() as conn:
        await _ensure_public_api_usage_table(conn)
        rows = await conn.fetch(sql)
    return [
        {
            "label": r["label"],
            "requests": r["requests"] or 0,
            "errors": r["errors"] or 0,
            "buyers": r["buyers"] or 0,
        }
        for r in rows
    ]


async def public_api_usage_breakdowns(days: int = 30) -> dict[str, list[dict]]:
    """Request counts by tier, endpoint, and category over the window,
    most-requested first. Category covers only requests that carried a
    valid category (the /v1/stories filter)."""
    days = max(1, min(int(days), 365))
    window = f"created_at >= NOW() - INTERVAL '{days} days'"
    async with get_pool().acquire() as conn:
        await _ensure_public_api_usage_table(conn)
        by_tier = await conn.fetch(
            f"""SELECT tier AS label, COUNT(*) AS requests
                FROM public_api_usage WHERE {window}
                GROUP BY tier ORDER BY requests DESC, tier"""
        )
        by_endpoint = await conn.fetch(
            f"""SELECT endpoint AS label, COUNT(*) AS requests
                FROM public_api_usage WHERE {window}
                GROUP BY endpoint ORDER BY requests DESC, endpoint"""
        )
        by_category = await conn.fetch(
            f"""SELECT category AS label, COUNT(*) AS requests
                FROM public_api_usage
                WHERE {window} AND category IS NOT NULL
                GROUP BY category ORDER BY requests DESC, category"""
        )
    return {
        "by_tier": [dict(r) for r in by_tier],
        "by_endpoint": [dict(r) for r in by_endpoint],
        "by_category": [dict(r) for r in by_category],
    }


async def public_api_usage_recent(limit: int = 20) -> list[dict]:
    """Most recent requests, newest first, with the time pre-formatted in
    America/New_York for the admin table. Buyer stays hashed; the page
    shows only a short prefix."""
    async with get_pool().acquire() as conn:
        await _ensure_public_api_usage_table(conn)
        rows = await conn.fetch(
            """SELECT
                 to_char(created_at AT TIME ZONE 'America/New_York',
                         'Mon DD, HH24:MI') AS time_et,
                 endpoint, tier, status_code, category, buyer_hash,
                 response_ms
               FROM public_api_usage
               ORDER BY created_at DESC, id DESC
               LIMIT $1""",
            max(1, min(int(limit), 100)),
        )
    return [dict(r) for r in rows]
