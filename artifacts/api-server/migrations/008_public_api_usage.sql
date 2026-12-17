-- CRRNT migration 008 — public /v1 API usage analytics (run once on the
-- live DB, e.g. psql "$DATABASE_URL" -f migrations/008_public_api_usage.sql).
-- Idempotent: safe to run twice. Mirrors the additions in schema.sql.
--
-- One row per /v1 request, written fire-and-forget by
-- routes/public_api.py::usage_logging_middleware and read through the admin
-- portal's Public API page (/admin/api-analytics). The application also
-- self-heals with CREATE TABLE IF NOT EXISTS on first use
-- (services/db.py::_ensure_public_api_usage_table), so this migration is
-- for the record, not a required deploy step.
--
-- Privacy: buyer_hash is a truncated SHA-256 of the RapidAPI username,
-- never the raw username. IPs, query strings, and headers are never
-- stored. Rejected requests (bad proxy secret, fail-closed 503) are logged
-- with tier='unauthorized' so probing is visible.
-- Retention: rows older than 90 days are purged by the daily cleanup
-- (services/ingestion.py::run_cleanup).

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
