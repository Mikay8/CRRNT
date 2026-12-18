# CRRNT public /v1 API

Marketplace surface (RapidAPI first) served by a separate Railway
service from this same codebase. It sells CRRNT's own work: rewritten
headline, 3-bullet summary, one-liner, narrated audio, plus a
summarize endpoint that applies the same format to a buyer's own
story text.
Publisher headlines, other people's posts, sentiment, internal fields,
and stock images are excluded by an allowlist serializer
(`routes/public_api.py`). Images are intentionally excluded from every
tier: stock licenses (Pixabay) allow commercial use inside a larger
work but do not permit standalone redistribution or sublicensing to API
buyers, so returning image URLs in a paid payload would be too close to
redistribution. Buyers can pair the text with their own imagery. No
customer content is stored; usage analytics keep only a hashed buyer ID
(see Analytics below).

## Endpoints

- `GET /v1/brief` — most recent day's brief across categories.
- `GET /v1/stories?category=business&limit=20` — most recent stories
  in the current 7-day window. `limit` clamps to the tier cap.
- `GET /v1/stories/{id}` — single story.
- `GET /v1/stories/{id}/audio` — redirect to a fresh presigned MP3.
- `GET /v1/digest?format=email|slack|discord` — Business tier only.
- `POST /v1/summarize` — summarize buyer-submitted story text in the
  CRRNT format (see below).

Read responses carry `window_days: 7`, `generated_at`, `totalCount`,
and an ETag (send `If-None-Match` for 304s). Payloads are cached in
memory for 10 minutes; a read request never triggers Claude, Fish, or
Grok. `GET` and `HEAD` both answer on `/api/healthz` (RapidAPI's
health checker probes with HEAD).

## Summarize

`POST /v1/summarize` takes JSON `{"title": "...", "text": "..."}`
(title optional, max 300 characters; text required, 100 to 10,000
characters) and returns `display_title`, exactly 3 plain-English
`bullets`, a wallet/life `one_liner`, `category`, and `stock_note`
(string or null, only when a ticker genuinely applies, never prices),
plus `tier`, `summaries_used`, `summaries_limit`,
`summaries_remaining`, and `month`. Text only in v1: no URL fetching.

Each summary costs real model tokens (Claude Haiku, 15-second SDK
timeout, no retries, hard 20-second total deadline), so summaries
have their own monthly
caps per buyer on top of the marketplace request quota: **Free 5,
Pro 300, Business 1,500** per calendar month (America/New_York),
enforced server-side by hashed buyer ID
(`public_api_summarize_usage`, migration 009, self-healing like the
usage table; needs INSERT/UPDATE on that table, CREATE once unless
the migration is run manually). The slot is reserved atomically
before the model call and released on any failure, so a failed
summary (502) never counts. Cap exceeded returns 429 with
used/limit/remaining and the reset date. Rate limit is 20/minute per
buyer. Typical latency is 2 to 4 seconds; this endpoint generates
fresh text instead of serving the cache. A hard 20-second total
deadline bounds generation: if the model has not answered by then,
the request fails fast with 502 and, like any failure, does not count
against the cap. Model-call duration and outcome are logged (never
the submitted content) so slow upstreams are visible in Railway logs.

No-storage posture: CRRNT does not store submitted stories or the
generated summaries: no database row, no cache, no log line carries
the content, and error responses never echo it. The text is sent to
Anthropic for processing (commercial API terms apply there) and
discarded when the response returns. The only persistence is the
monthly counter: hashed buyer ID, month, count. Buyers must have the
rights to the text they submit; that belongs in the listing terms.

Requires `ANTHROPIC_API_KEY` on the public-api service. Until it is
set, summarize returns 503 "Summarize is not configured" and every
other endpoint is unaffected. Use a separate key with a spend cap so
summarize traffic can never touch the ingestion budget.

## Tiers

| Tier | RapidAPI plan | Price | Per response | Includes |
| --- | --- | --- | --- | --- |
| Free | BASIC | $0 | Top 5 | Text only, one sample story with audio, 5 summaries/month, attribution required |
| Pro | PRO | $9/mo | 20/category, 50 all | Full depth, audio on every story, 7-day window, 300 summaries/month |
| Business | ULTRA/MEGA | $29/mo | 20/category, 50 all | Pro plus digest formats, commercial redistribution license, 1,500 summaries/month |

No tier includes images (see the license note above); do not advertise
images in listing copy.

Request quotas (100 / 5,000 / 50,000 per month) are set on the
marketplace plans. The plan header (`X-RapidAPI-Subscription`) is only
trusted when `X-RapidAPI-Proxy-Secret` matches
`RAPIDAPI_PROXY_SECRET`.

## Railway service setup (public-api)

Create a second service in the existing `crrnt-app` project from the
same GitHub repo, mirroring api-server's build settings:

- Source: GitHub `Mikay8/CRRNT`, branch `main`
- Root directory: `/artifacts/api-server`
- Builder: Railpack (default), no custom build command
- Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Healthcheck path: `/api/healthz`
- Region/replicas: US West, 1 replica to start

Environment variables to set on the public service ONLY:

- `SERVICE_ROLE=public_api` (required; without it the service would
  start the scheduler and double-run ingestion/digest/push/cleanup)
- `DATABASE_URL` (needs read access to stories, INSERT on
  `public_api_usage` for analytics, and INSERT/UPDATE on
  `public_api_summarize_usage` for summarize caps; both tables
  self-create on first use, so CREATE is needed once unless
  migrations 008/009 are run manually)
- `ANTHROPIC_API_KEY` (summarize only; use a separate key with a
  spend cap, not the ingestion key. Without it, summarize returns
  503 and the read endpoints are unaffected)
- `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`,
  `S3_ENDPOINT`, `S3_REGION` (audio presigning)
- `RAPIDAPI_PROXY_SECRET` (from the RapidAPI provider dashboard,
  Security tab; /v1 fails closed until this is set)
- `PORT` is provided by Railway

Do NOT copy these from api-server: `ADMIN_USERNAME`,
`ADMIN_PASSWORD`, `XAI_API_KEY`,
`FISH_AUDIO_API_KEY`, `FISH_AUDIO_VOICE_ID`, `JWT_SECRET`,
`SESSION_SECRET`, `RESEND_API_KEY`, `PIXABAY_API_KEY`,
`UNSPLASH_ACCESS_KEY`, `APITUBE_API_KEY`, `NEWSMESH_API_KEY`,
`DATABASE_PASSWORD`, `OLD_DB_URL`.

Local/dev only: `PUBLIC_API_ALLOW_ANONYMOUS=1` serves /v1 without a
proxy secret (free tier, or the plan header for tier testing). Never
set it in production.

## Notes

- Ingestion volume is unchanged. A category holds only as many
  stories as the 7-day window contains (about 5–6 today), so listing
  copy must promise "most recent in the current window", not 20 fresh
  stories per category.
- There is no 30-day archive yet; expired stories are deleted by
  cleanup. Adding text-only retention is the prerequisite for an
  archive tier.
- `wallet_impact` is currently null in the pipeline; the sellable
  impact field is `one_liner`. Do not advertise a wallet field until
  enrichment populates one.
- Terms for the listing: educational and general, not financial
  advice; attribution and source link required; no reselling the raw
  payload as a competing API.
- OpenAPI spec for the listing: `public_api_openapi.json` in this
  directory, generated from the app in the public_api role.

## Analytics

Every /v1 request is logged to the `public_api_usage` table and shown in
the admin portal at `/admin/api-analytics` (nav: Public API): requests
today / 7d / 30d, unique buyers, error rate, breakdowns by tier,
endpoint, and category, a 14-day daily series, and the last 20 requests.
A summary strip on `/admin/analytics` links to it.

What is logged per request: timestamp, endpoint label
(brief/stories/story/audio/digest/summarize), tier (free/pro/business, or
unauthorized when auth itself failed, so probing and the fail-closed 503
state are visible), status code, the category when a valid one was
requested, response time in ms, and a buyer ID that is a truncated
SHA-256 hash of the RapidAPI username. The raw username, IP address,
query string, and headers are never stored, so unique buyers can be
counted without keeping customer identities.

Logging is fire-and-forget (`usage_logging_middleware` in
`routes/public_api.py`, installed outermost in `main.py` so rate-limit
429s are captured too): a logging or database failure never breaks or
slows a response. The table self-heals with `CREATE TABLE IF NOT EXISTS`
on first use (`services/db.py`), so no manual migration step is needed;
`migrations/008_public_api_usage.sql` and `schema.sql` carry the same DDL
for the record. Rows older than 90 days are purged by the daily cleanup.
