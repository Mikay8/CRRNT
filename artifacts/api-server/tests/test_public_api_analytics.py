"""Tests for public /v1 usage analytics + the digest brief-size fix.

Run from artifacts/api-server:
    python -m pytest tests/test_public_api_analytics.py -q
No database or network: story loaders, the usage recorder, and the db
pool are stubbed.
"""
from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routes import public_api  # noqa: E402
from services import db  # noqa: E402

SECRET = "test-proxy-secret"
NOW = datetime.now(timezone.utc)


def make_story(i: int, hours_ago: float, category: str = "business") -> dict:
    return {
        "id": f"story-{i}",
        "display_title": f"CRRNT headline {i}",
        "category": category,
        "published_at": NOW - timedelta(hours=hours_ago),
        "created_at": NOW - timedelta(hours=hours_ago),
        "source_url": f"https://www.publisher.example/news/{i}",
        "media_url": f"https://images.example/{i}.jpg",
        "image_credit_name": "Photographer",
        "image_credit_url": "https://images.example/photographer",
        "image_source": "pixabay",
        "summary": f"Summary {i}",
        "body_bullets": [f"Bullet {i}"],
        "stock_note": None,
        "one_liner": f"Takeaway {i}",
        "tts_url": f"story-audio/story-{i}.mp3",
    }


# 8 stories from today + 35 older ones still inside the 7-day window:
# the shape live testing found (43 window stories, ~8 in the brief).
TODAY = [make_story(i, hours_ago=i) for i in range(8)]
OLDER = [make_story(100 + i, hours_ago=48 + i * 3) for i in range(35)]
STORIES = TODAY + OLDER


@pytest.fixture()
def recorded(monkeypatch):
    calls: list[dict] = []

    async def fake_recorder(**fields):
        calls.append(fields)

    monkeypatch.setattr(public_api, "usage_recorder", fake_recorder)
    return calls


@pytest.fixture()
def client(monkeypatch, recorded):
    monkeypatch.setenv("RAPIDAPI_PROXY_SECRET", SECRET)
    monkeypatch.delenv("PUBLIC_API_ALLOW_ANONYMOUS", raising=False)
    public_api.clear_cache()

    async def load_feed():
        return list(STORIES)

    async def load_story(ref: str):
        for story in STORIES:
            if story["id"] == ref:
                return story
        return None

    monkeypatch.setattr(public_api, "stories_loader", load_feed)
    monkeypatch.setattr(public_api, "story_loader", load_story)
    app = FastAPI()
    app.middleware("http")(public_api.usage_logging_middleware)
    app.include_router(public_api.router)
    return TestClient(app, raise_server_exceptions=False)


def headers(plan: str = "PRO", secret: str = SECRET, user: str = "buyer-one"):
    return {
        "X-RapidAPI-Proxy-Secret": secret,
        "X-RapidAPI-Subscription": plan,
        "X-RapidAPI-User": user,
    }


def wait_for_calls(calls: list, count: int) -> None:
    """Logging is fire-and-forget; poll briefly for the background task."""
    for _ in range(200):
        if len(calls) >= count:
            return
        time.sleep(0.01)
    raise AssertionError(f"expected {count} usage rows, got {len(calls)}")


def test_request_logged_with_hashed_buyer(client, recorded):
    res = client.get(
        "/v1/stories?category=business&limit=5", headers=headers("PRO")
    )
    assert res.status_code == 200
    wait_for_calls(recorded, 1)
    row = recorded[0]
    assert row["endpoint"] == "stories"
    assert row["tier"] == "pro"
    assert row["status_code"] == 200
    assert row["category"] == "business"
    assert isinstance(row["response_ms"], int)
    expected = hashlib.sha256(b"buyer-one").hexdigest()[:16]
    assert row["buyer_hash"] == expected
    # The raw username appears nowhere in what gets stored.
    assert "buyer-one" not in repr(row)


def test_invalid_category_not_stored(client, recorded):
    res = client.get("/v1/stories?category=nope", headers=headers("PRO"))
    assert res.status_code == 400
    wait_for_calls(recorded, 1)
    assert recorded[0]["category"] is None
    assert recorded[0]["status_code"] == 400
    assert recorded[0]["tier"] == "pro"


def test_unauthorized_requests_logged(client, recorded):
    forged = client.get(
        "/v1/brief", headers=headers("ULTRA", secret="wrong-secret")
    )
    assert forged.status_code == 403
    wait_for_calls(recorded, 1)
    assert recorded[0]["tier"] == "unauthorized"
    assert recorded[0]["status_code"] == 403
    assert recorded[0]["endpoint"] == "brief"


def test_fail_closed_503_logged_as_unauthorized(client, recorded, monkeypatch):
    monkeypatch.delenv("RAPIDAPI_PROXY_SECRET")
    res = client.get("/v1/brief", headers=headers("PRO"))
    assert res.status_code == 503
    wait_for_calls(recorded, 1)
    assert recorded[0]["tier"] == "unauthorized"
    assert recorded[0]["status_code"] == 503


def test_logging_failure_does_not_break_response(client, monkeypatch):
    async def exploding_recorder(**fields):
        raise RuntimeError("database is down")

    monkeypatch.setattr(public_api, "usage_recorder", exploding_recorder)
    res = client.get("/v1/brief", headers=headers("BASIC"))
    assert res.status_code == 200
    assert res.json()["tier"] == "free"
    # Give the background task a chance to fail; response already served.
    time.sleep(0.1)


def test_non_v1_paths_not_logged(client, recorded):
    assert client.get("/api/healthz").status_code == 404
    time.sleep(0.1)
    assert recorded == []


def test_digest_is_brief_sized_not_window_sized(client):
    brief = client.get("/v1/brief", headers=headers("ULTRA")).json()
    digest = client.get(
        "/v1/digest?format=email", headers=headers("ULTRA")
    ).json()
    assert len(STORIES) == 43
    assert brief["totalCount"] == len(TODAY)
    assert digest["totalCount"] == len(TODAY)
    assert len(digest["stories"]) == len(TODAY)
    assert digest["content"].count("CRRNT headline") == len(TODAY)


# ── db layer shape (stubbed pool) ─────────────────────────────────────


class _FakeConn:
    def __init__(self):
        self.executed: list[str] = []

    async def execute(self, sql, *args):
        self.executed.append(sql)
        return "DELETE 0"

    async def fetchrow(self, sql, *args):
        return {
            "requests_today": 3, "requests_7d": 10, "requests_30d": 40,
            "buyers_7d": 2, "buyers_30d": 5, "errors_30d": 4,
            "unauthorized_30d": 1, "avg_response_ms_7d": 42,
        }

    async def fetch(self, sql, *args):
        return []


class _FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _FakeAcquire(self.conn)


def test_summary_shape_and_table_self_heal_once(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(db, "get_pool", lambda: _FakePool(conn))
    monkeypatch.setattr(db, "_public_api_usage_ready", False)

    summary = asyncio.run(db.public_api_usage_summary())
    assert summary["requests_today"] == 3
    assert summary["buyers_30d"] == 5
    assert summary["error_rate_30d"] == 10.0
    assert summary["avg_response_ms_7d"] == 42

    # Second call in the same process does not re-run the DDL.
    asyncio.run(db.public_api_usage_summary())
    ddl_runs = [s for s in conn.executed if "CREATE TABLE" in s]
    assert len(ddl_runs) == 1
    assert "public_api_usage" in ddl_runs[0]


# ── Admin page render (stubbed db) ────────────────────────────────────


def _admin_client(monkeypatch, summary, series, breakdowns, recent):
    from routes import admin_portal

    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-password")

    async def fake_summary():
        return summary

    async def fake_series(days=14):
        return series

    async def fake_breakdowns(days=30):
        return breakdowns

    async def fake_recent(limit=20):
        return recent

    monkeypatch.setattr(db, "public_api_usage_summary", fake_summary)
    monkeypatch.setattr(db, "public_api_usage_series", fake_series)
    monkeypatch.setattr(db, "public_api_usage_breakdowns", fake_breakdowns)
    monkeypatch.setattr(db, "public_api_usage_recent", fake_recent)
    app = FastAPI()
    app.include_router(admin_portal.router)
    return TestClient(app, raise_server_exceptions=False)


EMPTY_SUMMARY = {
    "requests_today": 0, "requests_7d": 0, "requests_30d": 0,
    "buyers_7d": 0, "buyers_30d": 0, "errors_30d": 0,
    "error_rate_30d": 0, "unauthorized_30d": 0, "avg_response_ms_7d": None,
}


def test_admin_api_analytics_empty_state(monkeypatch):
    client = _admin_client(
        monkeypatch,
        dict(EMPTY_SUMMARY),
        [{"label": "Dec 17", "requests": 0, "errors": 0, "buyers": 0}],
        {"by_tier": [], "by_endpoint": [], "by_category": []},
        [],
    )
    res = client.get(
        "/admin/api-analytics", auth=("admin", "test-password")
    )
    assert res.status_code == 200
    assert "Public API" in res.text
    assert "No API requests recorded yet" in res.text
    assert "No requests recorded yet" in res.text


def test_admin_api_analytics_populated(monkeypatch):
    summary = {
        **EMPTY_SUMMARY,
        "requests_today": 12, "requests_7d": 60, "requests_30d": 200,
        "buyers_7d": 4, "buyers_30d": 9, "errors_30d": 10,
        "error_rate_30d": 5.0, "unauthorized_30d": 3,
        "avg_response_ms_7d": 35,
    }
    client = _admin_client(
        monkeypatch,
        summary,
        [{"label": "Dec 17", "requests": 12, "errors": 1, "buyers": 4}],
        {
            "by_tier": [{"label": "pro", "requests": 150}],
            "by_endpoint": [{"label": "brief", "requests": 120}],
            "by_category": [{"label": "business", "requests": 80}],
        },
        [{
            "time_et": "Dec 17, 10:30", "endpoint": "brief", "tier": "pro",
            "status_code": 200, "category": None,
            "buyer_hash": "abcdef0123456789", "response_ms": 21,
        }],
    )
    res = client.get(
        "/admin/api-analytics", auth=("admin", "test-password")
    )
    assert res.status_code == 200
    assert "Unique Buyers" in res.text
    assert "abcdef01" in res.text
    assert "abcdef0123456789" not in res.text  # only the short prefix shows
    assert "Dec 17, 10:30" in res.text
