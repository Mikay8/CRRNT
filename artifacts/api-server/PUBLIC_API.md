# CRRNT public /v1 API

Read-only marketplace surface (RapidAPI first) served by a separate
Railway service from this same codebase. It sells CRRNT's own work:
rewritten headline, 3-bullet summary, one-liner, narrated audio.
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

Responses carry `window_days: 7`, `generated_at`, `totalCount`, and an
ETag (send `If-None-Match` for 304s). Payloads are cached in memory
for 10 minutes; a request never triggers Claude, Fish, or Grok.

## Tiers

| Tier | RapidAPI plan | Price | Per response | Includes |
| --- | --- | --- | --- | --- |
| Free | BASIC | $0 | Top 5 | Text only, one sample story with audio, attribution required |
| Pro | PRO | $25/mo | 20/category, 50 all | Full depth, audio on every story, 7-day window |
| Business | ULTRA/MEGA | $79/mo | 20/category, 50 all | Pro plus digest formats and commercial redistribution license |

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
- `DATABASE_URL` (needs read access to stories plus INSERT on
  `public_api_usage` for analytics; the table self-creates on first use,
  so CREATE is needed once unless migration 008 is run manually)
- `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`,
  `S3_ENDPOINT`, `S3_REGION` (audio presigning)
- `RAPIDAPI_PROXY_SECRET` (from the RapidAPI provider dashboard,
  Security tab; /v1 fails closed until this is set)
- `PORT` is provided by Railway

Do NOT copy these from api-server: `ADMIN_USERNAME`,
`ADMIN_PASSWORD`, `ANTHROPIC_API_KEY`, `XAI_API_KEY`,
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
(brief/stories/story/audio/digest), tier (free/pro/business, or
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
