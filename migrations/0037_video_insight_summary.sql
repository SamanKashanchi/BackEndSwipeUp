-- ============================================================
-- 0037 — Store the Library "Breakdown" summary per video
-- ============================================================
-- The AI breakdown (about / hook / hook_type / why / beats) is written once
-- by swipeup-api the first time anyone needs it, then read from here by
-- every user. Safe to re-run.
-- ============================================================
BEGIN;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS insight_summary    JSONB;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS insight_summary_at TIMESTAMPTZ;
COMMIT;
