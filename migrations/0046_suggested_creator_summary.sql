-- One-line, user-facing description of a suggested page ("Hand-drawn stick figures explaining dark psychology").
-- Shown under the handle on the onboarding suggestion cards. The suggest job writes it for new pages
-- and backfills approved pages that have none.
ALTER TABLE suggested_creators ADD COLUMN IF NOT EXISTS summary TEXT;
