-- CRRNT migration 009 — public /v1 summarize monthly caps (run once on
-- the live DB, e.g. psql "$DATABASE_URL" -f
-- migrations/009_public_api_summarize_usage.sql). Idempotent: safe to
-- run twice. Mirrors the additions in schema.sql.
--
-- POST /v1/summarize costs real model tokens per call, so each buyer
-- has a monthly cap by tier (Free 5, Pro 300, Business 1500), enforced
-- with an atomic reserve-before-call in services/db.py
-- (reserve_summarize_slot / release_summarize_slot). A failed summary
-- releases its slot and never counts. The application also self-heals
-- with CREATE TABLE IF NOT EXISTS on first use, so this migration is
-- for the record, not a required deploy step.
--
-- Privacy: only the hashed buyer ID (truncated SHA-256 of the RapidAPI
-- username), the month (YYYY-MM, America/New_York), and the count are
-- stored. Submitted story text and generated summaries are never
-- persisted anywhere.

CREATE TABLE IF NOT EXISTS public_api_summarize_usage (
  buyer_hash TEXT NOT NULL,
  month TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (buyer_hash, month)
);
