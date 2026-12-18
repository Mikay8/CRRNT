"""Focused tests for POST /v1/summarize and HEAD /api/healthz.

Run from artifacts/api-server:
    python -m pytest tests/test_public_api_summarize.py -q
No database, network, or real Anthropic calls: the model generator and
the monthly-cap counter are mocked in memory.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routes import health, public_api  # noqa: E402

SECRET = "test-proxy-secret"
MARKER = "ZQXW-UNIQUE-SUBMITTED-TEXT-9173"
STORY_TEXT = (
    f"{MARKER} The city council voted on Tuesday to raise bus fares "
    "by 25 cents starting in January, the first increase in six years. "
    "Officials said the change covers higher fuel and driver costs and "
    "keeps weekend service running. Riders who buy monthly passes "
    "will pay about five dollars more each month."
)
GOOD_JSON = json.dumps({
    "display_title": "Your bus pass is about to cost more",
    "bullets": [
        "The city council voted Tuesday to raise bus fares by 25 cents in January.",
        "It is the first increase in six years, driven by fuel and driver costs.",
        "Monthly pass holders will pay about five dollars more each month.",
    ],
    "one_liner": "If you ride the bus daily, budget about five extra dollars a month.",
    "category": "government",
    "stock_note": None,
})


class FakeCounter:
    """In-memory stand-in for the db.py cap functions, same semantics:
    reserve increments only below cap, release floors at 0."""

    def __init__(self):
        self.counts: dict[tuple[str, str], int] = {}
        self.calls: list[tuple] = []

    async def reserve(self, buyer_hash, month, cap):
        self.calls.append(("reserve", buyer_hash, month, cap))
        key = (buyer_hash, month)
        current = self.counts.get(key, 0)
        if current >= cap:
            return None
        self.counts[key] = current + 1
        return current + 1

    async def release(self, buyer_hash, month):
        self.calls.append(("release", buyer_hash, month))
        key = (buyer_hash, month)
        self.counts[key] = max(0, self.counts.get(key, 0) - 1)

    async def usage(self, buyer_hash, month):
        self.calls.append(("usage", buyer_hash, month))
        return self.counts.get((buyer_hash, month), 0)


@pytest.fixture()
def counter(monkeypatch):
    fake = FakeCounter()
    monkeypatch.setattr(public_api, "summarize_reserver", fake.reserve)
    monkeypatch.setattr(public_api, "summarize_releaser", fake.release)
    monkeypatch.setattr(public_api, "summarize_usage_getter", fake.usage)
    return fake


@pytest.fixture()
def generated(monkeypatch):
    calls = []

    async def fake_generator(title, text):
        calls.append((title, text))
        return GOOD_JSON

    monkeypatch.setattr(public_api, "summarize_generator", fake_generator)
    return calls


@pytest.fixture()
def client(monkeypatch, counter, generated):
    monkeypatch.setenv("RAPIDAPI_PROXY_SECRET", SECRET)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.delenv("PUBLIC_API_ALLOW_ANONYMOUS", raising=False)
    app = FastAPI()
    app.middleware("http")(public_api.usage_logging_middleware)
    app.include_router(public_api.router)
    app.include_router(health.router, prefix="/api")
    return TestClient(app, raise_server_exceptions=False)


def headers(plan="BASIC", secret=SECRET, user="buyer-one"):
    h = {"X-RapidAPI-Proxy-Secret": secret, "X-RapidAPI-Subscription": plan}
    if user is not None:
        h["X-RapidAPI-User"] = user
    return h


def post(client, plan="BASIC", body=None, **kw):
    return client.post(
        "/v1/summarize",
        json=body if body is not None else {"title": "Bus fares", "text": STORY_TEXT},
        headers=headers(plan, **kw),
    )


def test_summarize_success_shape_and_counts(client, counter, generated):
    res = post(client, "PRO")
    assert res.status_code == 200
    body = res.json()
    assert body["tier"] == "pro"
    assert body["display_title"] == "Your bus pass is about to cost more"
    assert len(body["bullets"]) == 3
    assert body["one_liner"]
    assert body["category"] == "government"
    assert body["stock_note"] is None
    assert body["summaries_used"] == 1
    assert body["summaries_limit"] == 300
    assert body["summaries_remaining"] == 299
    assert res.headers["cache-control"] == "no-store"
    # Generator saw the submitted text; the counter never did.
    assert MARKER in generated[0][1]
    assert MARKER not in json.dumps(counter.calls)


def test_summarize_auth_rejection(client, generated):
    assert client.post("/v1/summarize", json={"text": STORY_TEXT}).status_code == 403
    forged = post(client, "ULTRA", secret="nope")
    assert forged.status_code == 403
    assert generated == []


def test_summarize_requires_buyer_header(client, generated):
    res = post(client, user=None)
    assert res.status_code == 400
    assert generated == []


def test_summarize_missing_key_is_503_and_uncounted(client, counter, generated, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    res = post(client)
    assert res.status_code == 503
    assert res.json()["detail"] == "Summarize is not configured"
    assert generated == []
    assert counter.calls == []


def test_free_cap_is_five_then_429(client, counter):
    for expected_used in range(1, 6):
        res = post(client, "BASIC")
        assert res.status_code == 200
        assert res.json()["summaries_used"] == expected_used
        assert res.json()["summaries_limit"] == 5
    res = post(client, "BASIC")
    assert res.status_code == 429
    body = res.json()
    assert body["summaries_used"] == 5
    assert body["summaries_limit"] == 5
    assert body["summaries_remaining"] == 0
    assert body["month"]
    assert body["resets_on"] > body["month"]
    # A different buyer has their own counter.
    assert post(client, "BASIC", user="buyer-two").status_code == 200


def test_malformed_model_output_502_and_cap_released(client, counter, monkeypatch):
    async def bad_generator(title, text):
        return "not json at all"

    monkeypatch.setattr(public_api, "summarize_generator", bad_generator)
    res = post(client, "BASIC")
    assert res.status_code == 502
    assert MARKER not in res.text
    # Slot released: the buyer still has all 5.
    month = public_api._summarize_month()[0]
    key = (public_api.hash_buyer("buyer-one"), month)
    assert counter.counts[key] == 0


def test_upstream_failure_502_and_cap_released(client, counter, monkeypatch):
    async def failing_generator(title, text):
        raise public_api.SummarizeUpstreamError

    monkeypatch.setattr(public_api, "summarize_generator", failing_generator)
    assert post(client, "PRO").status_code == 502
    month = public_api._summarize_month()[0]
    key = (public_api.hash_buyer("buyer-one"), month)
    assert counter.counts[key] == 0


def test_slow_generator_hits_deadline_502_and_cap_released(
    client, counter, monkeypatch
):
    cancelled = []

    async def slow_generator(title, text):
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return GOOD_JSON

    monkeypatch.setattr(public_api, "summarize_generator", slow_generator)
    monkeypatch.setattr(public_api, "SUMMARIZE_DEADLINE_SECONDS", 0.05)
    started = time.monotonic()
    res = post(client, "BASIC")
    elapsed = time.monotonic() - started
    assert res.status_code == 502
    assert MARKER not in res.text
    # Failed fast at the deadline, not after the generator's 1s sleep,
    # and cancellation propagated into the generator task.
    assert elapsed < 0.5
    assert cancelled == [True]
    # Timeout never counts: the buyer still has all 5.
    month = public_api._summarize_month()[0]
    key = (public_api.hash_buyer("buyer-one"), month)
    assert counter.counts[key] == 0


def test_invalid_category_and_bullet_count_rejected(client, monkeypatch):
    for payload in (
        {**json.loads(GOOD_JSON), "category": "astrology"},
        {**json.loads(GOOD_JSON), "bullets": ["only", "two"]},
        {**json.loads(GOOD_JSON), "bullets": ["a", "b", "c", "d"]},
    ):
        async def gen(title, text, payload=payload):
            return json.dumps(payload)

        monkeypatch.setattr(public_api, "summarize_generator", gen)
        assert post(client, "PRO").status_code == 502


def test_fenced_json_and_price_stock_note_sanitized(client, monkeypatch):
    payload = {**json.loads(GOOD_JSON), "stock_note": "ACME at $42.10"}

    async def gen(title, text):
        return "```json\n" + json.dumps(payload) + "\n```"

    monkeypatch.setattr(public_api, "summarize_generator", gen)
    res = post(client, "PRO")
    assert res.status_code == 200
    assert res.json()["stock_note"] is None


def test_oversize_and_short_text_rejected_without_echo(client, generated):
    big = MARKER + " " + ("word " * 3000)
    res = post(client, body={"text": big})
    assert res.status_code == 413
    assert MARKER not in res.text

    res = post(client, body={"title": MARKER + "x" * 400, "text": STORY_TEXT})
    assert res.status_code == 413
    assert MARKER not in res.text

    res = post(client, body={"text": "too short"})
    assert res.status_code == 422

    res = post(client, body={"text": 12345})
    assert res.status_code == 422
    assert generated == []


def test_submitted_text_not_stored_or_logged(client, counter, monkeypatch):
    recorded = []

    async def fake_recorder(**fields):
        recorded.append(fields)

    monkeypatch.setattr(public_api, "usage_recorder", fake_recorder)
    res = post(client, "BASIC")
    assert res.status_code == 200
    assert MARKER not in res.text
    # Usage logging is fire-and-forget; give the task a moment.
    import time

    for _ in range(100):
        if recorded:
            break
        time.sleep(0.01)
    # Usage log row: endpoint label only, no content anywhere.
    assert recorded and recorded[-1]["endpoint"] == "summarize"
    assert MARKER not in json.dumps(recorded, default=str)
    assert MARKER not in json.dumps(counter.calls)
    # Nothing landed in the read-response cache either.
    assert MARKER not in json.dumps(public_api._cache, default=str)


def test_claude_call_passes_no_temperature_kwarg(monkeypatch):
    """Regression: the deployed Anthropic SDK rejects a temperature
    kwarg with TypeError (ranking/social-sentiment bug, 2026-11-05).
    _call_claude_summarize shipped with temperature=0 and 502'd every
    production summarize call (2026-12-18). The real call must omit it."""
    import asyncio
    from types import SimpleNamespace

    captured = {}

    class FakeMessages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            block = SimpleNamespace(type="text", text=GOOD_JSON)
            return SimpleNamespace(content=[block])

    fake_client = SimpleNamespace(messages=FakeMessages())
    monkeypatch.setattr(
        public_api, "_get_anthropic_client", lambda: fake_client
    )

    result = asyncio.run(
        public_api._call_claude_summarize("Bus fares", STORY_TEXT)
    )
    assert result == GOOD_JSON
    assert "temperature" not in captured
    assert captured["model"] == public_api.SUMMARIZE_MODEL
    assert captured["max_tokens"] == public_api.SUMMARIZE_MAX_TOKENS


def test_head_healthz(client):
    assert client.get("/api/healthz").status_code == 200
    assert client.get("/api/healthz").json() == {"status": "ok"}
    assert client.head("/api/healthz").status_code == 200


def test_public_role_openapi_and_rate_limiter():
    code = (
        "import main\n"
        "spec = main.app.openapi()\n"
        "print(spec['info']['title'])\n"
        "print(sorted(spec['paths']['/v1/summarize']))\n"
        "print(sorted(spec['paths']['/api/healthz']))\n"
        "print(main._public_summarize_limiter.limit)\n"
    )
    env = {**os.environ, "SERVICE_ROLE": "public_api"}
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
    lines = out.stdout.splitlines()
    assert lines[0] == "Daily News Summary API by CRRNT"
    assert lines[1] == "['post']"
    assert "head" in lines[2] and "get" in lines[2]
    assert lines[3] == "20"
