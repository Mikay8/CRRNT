"""Focused tests for the public /v1 API.

Run from artifacts/api-server:
    python -m pytest tests/test_public_api.py -q
No database or network: story loaders are stubbed.
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routes import public_api  # noqa: E402

SECRET = "test-proxy-secret"
NOW = datetime.now(timezone.utc)


def make_story(i: int, category: str = "business") -> dict:
    return {
        "id": f"story-{i}",
        "external_id": f"https://publisher.example/{i}",
        "title": f"Publisher headline {i}",
        "display_title": f"CRRNT headline {i}",
        "slug": f"story-{i}",
        "category": category,
        "published_at": NOW - timedelta(hours=i),
        "created_at": NOW - timedelta(hours=i),
        "source_url": f"https://www.publisher.example/news/{i}",
        "media_url": f"https://images.example/{i}.jpg",
        "image_credit_name": "Photographer",
        "image_credit_url": "https://images.example/photographer",
        "image_source": "pixabay",
        "summary": f"Summary {i}",
        "body_bullets": [f"Bullet one {i}", f"Bullet two {i}", f"Bullet three {i}"],
        "explainers": [{"term": "x", "blurb": "y"}],
        "life_impact": "secret life",
        "wallet_impact": "secret wallet",
        "stock_note": "ACME (Acme Corp)",
        "one_liner": f"Takeaway {i}",
        "tts_url": f"story-audio/story-{i}.mp3",
        "sentiment_label": "positive",
        "sentiment_score": 0.9,
        "people_say": "people say things",
        "featured_posts": [{"text": "someone else's post"}],
        "expires_at": NOW + timedelta(days=7),
    }


STORIES = [make_story(i) for i in range(30)] + [
    make_story(100 + i, category="sports") for i in range(3)
]


@pytest.fixture()
def client(monkeypatch):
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
    monkeypatch.setattr(
        public_api.audio_storage,
        "presigned_audio_url",
        lambda key: f"https://storage.example/{key}?signed=1",
    )
    app = FastAPI()
    app.include_router(public_api.router)
    return TestClient(app, raise_server_exceptions=False)


def headers(plan: str = "BASIC", secret: str = SECRET) -> dict:
    return {
        "X-RapidAPI-Proxy-Secret": secret,
        "X-RapidAPI-Subscription": plan,
        "X-RapidAPI-User": "buyer-one",
    }


EXCLUDED = {
    "title", "external_id", "slug", "explainers", "life_impact",
    "wallet_impact", "sentiment_label", "sentiment_score",
    "people_say", "featured_posts", "expires_at", "tts_url",
    # Stock images are never redistributed through the paid API:
    # Pixabay's license does not permit standalone redistribution or
    # sublicensing to API buyers.
    "media_url", "image_credit_name", "image_credit_url", "image_source",
}


def test_serializer_allowlist_excludes_non_sellable_fields(client):
    res = client.get("/v1/stories/story-1", headers=headers("PRO"))
    assert res.status_code == 200
    story = res.json()["story"]
    assert not (EXCLUDED & story.keys())
    assert story["display_title"] == "CRRNT headline 1"
    assert story["body_bullets"][0] == "Bullet one 1"
    assert story["source_domain"] == "publisher.example"
    assert story["audio_url"] == "/v1/stories/story-1/audio"


def test_no_image_fields_in_any_tier(client):
    # Fixture rows carry media_url/image credits; no tier may return
    # them, and the digest must not embed image URLs either.
    image_fields = {
        "media_url", "image_credit_name", "image_credit_url", "image_source",
    }
    for plan in ("BASIC", "PRO", "ULTRA"):
        res = client.get("/v1/stories?limit=50", headers=headers(plan))
        assert res.status_code == 200
        for story in res.json()["stories"]:
            assert not (image_fields & story.keys())
        res = client.get("/v1/brief", headers=headers(plan))
        assert res.status_code == 200
        for story in res.json()["stories"]:
            assert not (image_fields & story.keys())
        res = client.get("/v1/stories/story-1", headers=headers(plan))
        assert res.status_code == 200
        assert not (image_fields & res.json()["story"].keys())
    res = client.get("/v1/digest?format=email", headers=headers("ULTRA"))
    assert res.status_code == 200
    assert "images.example" not in res.json()["content"]


def test_free_tier_is_text_only_with_one_sample_audio(client):
    res = client.get("/v1/brief", headers=headers("BASIC"))
    assert res.status_code == 200
    body = res.json()
    assert body["tier"] == "free"
    assert body["window_days"] == 7
    assert len(body["stories"]) == 5
    with_audio = [s for s in body["stories"] if s["audio_url"]]
    assert len(with_audio) == 1
    assert with_audio[0]["id"] == "story-0"


def test_secret_required_and_plan_header_not_trusted_without_it(client):
    assert client.get("/v1/brief").status_code == 403
    forged = client.get(
        "/v1/brief",
        headers={"X-RapidAPI-Subscription": "ULTRA"},
    )
    assert forged.status_code == 403
    wrong = client.get("/v1/brief", headers=headers("ULTRA", secret="nope"))
    assert wrong.status_code == 403


def test_fail_closed_when_secret_unconfigured(client, monkeypatch):
    monkeypatch.delenv("RAPIDAPI_PROXY_SECRET")
    assert client.get("/v1/brief", headers=headers()).status_code == 503
    monkeypatch.setenv("PUBLIC_API_ALLOW_ANONYMOUS", "1")
    public_api.clear_cache()
    assert client.get("/v1/brief").status_code == 200


def test_tier_limits_clamp(client):
    free = client.get(
        "/v1/stories?category=business&limit=20", headers=headers("BASIC")
    ).json()
    assert free["limit"] == 5
    assert len(free["stories"]) == 5

    pro = client.get(
        "/v1/stories?category=business&limit=20", headers=headers("PRO")
    ).json()
    assert pro["limit"] == 20
    assert len(pro["stories"]) == 20

    pro_all = client.get("/v1/stories?limit=100", headers=headers("PRO")).json()
    assert pro_all["limit"] == 50
    assert len(pro_all["stories"]) == 33


def test_category_validation(client):
    res = client.get("/v1/stories?category=nope", headers=headers("PRO"))
    assert res.status_code == 400
    ok = client.get("/v1/stories?category=sports", headers=headers("PRO"))
    assert ok.status_code == 200
    assert ok.json()["totalCount"] == 3


def test_cache_etag_304(client):
    first = client.get("/v1/stories?category=business", headers=headers("PRO"))
    assert first.status_code == 200
    etag = first.headers["etag"]
    second = client.get(
        "/v1/stories?category=business",
        headers={**headers("PRO"), "If-None-Match": etag},
    )
    assert second.status_code == 304


def test_audio_gating(client):
    sample = client.get(
        "/v1/stories/story-0/audio", headers=headers("BASIC"),
        follow_redirects=False,
    )
    assert sample.status_code in (302, 307)
    locked = client.get(
        "/v1/stories/story-1/audio", headers=headers("BASIC"),
        follow_redirects=False,
    )
    assert locked.status_code == 403
    paid = client.get(
        "/v1/stories/story-1/audio", headers=headers("PRO"),
        follow_redirects=False,
    )
    assert paid.status_code in (302, 307)
    assert "storage.example" in paid.headers["location"]


def test_digest_business_only(client):
    assert client.get("/v1/digest", headers=headers("PRO")).status_code == 403
    res = client.get("/v1/digest?format=slack", headers=headers("ULTRA"))
    assert res.status_code == 200
    assert res.json()["format"] == "slack"
    assert "CRRNT headline 0" in res.json()["content"]
    bad = client.get("/v1/digest?format=carrier-pigeon", headers=headers("ULTRA"))
    assert bad.status_code == 400


def test_story_not_found(client):
    assert client.get("/v1/stories/missing", headers=headers("PRO")).status_code == 404


def _routes_for_role(role: str) -> set[str]:
    code = (
        "import main\n"
        "print('\\n'.join(sorted(main.app.openapi()['paths'])))\n"
    )
    env = {**os.environ, "SERVICE_ROLE": role}
    env.pop("DATABASE_URL", None)
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return set(out.stdout.splitlines())


def test_public_role_mounts_only_health_and_v1():
    routes = _routes_for_role("public_api")
    assert "/v1/brief" in routes
    assert "/api/healthz" in routes
    assert not any(r.startswith("/admin") for r in routes)
    assert not any(r.startswith("/api/auth") for r in routes)
    assert not any(r.startswith("/api/stories") for r in routes)
    assert "/api/feedback" not in routes
    assert "/api/push-token" not in routes
    assert "/api/config" not in routes


def test_app_role_keeps_existing_routes():
    routes = _routes_for_role("app")
    assert "/v1/brief" in routes
    assert "/api/stories/daily" in routes
    assert "/api/feedback" in routes
    assert any(r.startswith("/admin") for r in routes)
