-- ============================================================
-- 0035 — Scripts (SwipeUp Animation) + transcript tracking
-- ============================================================
-- 1. scripts: a channel's written video scripts (Create → Script step).
--    Linked to the channel (accounts), the saved Reel it remakes (videos)
--    and the preset niche used for examples (preset_niches).
--    beats = JSON array of {"label": "...", "text": "..."} (5 beats today).
-- 2. videos: columns to track speech-to-text. videos.transcript already
--    exists (0001) and stays the place the text lives.
--
-- RLS ON with no policies: only swipeup-api and the Cloud Run jobs
-- (direct DATABASE_URL connection) touch these tables. Safe to re-run.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS scripts (
    script_id        UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id       TEXT        NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
    user_id          TEXT        NOT NULL,            -- Firebase UID that wrote it
    source           TEXT        NOT NULL CHECK (source IN ('reel', 'idea')),
    video_id         TEXT        REFERENCES videos(video_id) ON DELETE SET NULL,  -- NULL if the Reel was deleted
    idea             TEXT,
    preset_niche_id  TEXT        REFERENCES preset_niches(niche_id) ON DELETE SET NULL,
    niche_name       TEXT,                            -- typed-in niche, or the preset's name at save time
    emotion          TEXT        NOT NULL,
    hook_type        TEXT,
    hook_line        TEXT,
    structure        TEXT        NOT NULL,
    length_sec       INTEGER     NOT NULL CHECK (length_sec BETWEEN 5 AND 600),
    beats            JSONB       NOT NULL,
    word_count       INTEGER,
    different_pct    INTEGER     CHECK (different_pct BETWEEN 0 AND 100),
    status           TEXT        NOT NULL DEFAULT 'script',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS scripts_account_created_idx ON scripts (account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS scripts_video_idx ON scripts (video_id) WHERE video_id IS NOT NULL;

ALTER TABLE scripts ENABLE ROW LEVEL SECURITY;

ALTER TABLE videos ADD COLUMN IF NOT EXISTS transcribed_at       TIMESTAMPTZ;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS transcript_language  TEXT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS transcript_error     TEXT;
-- The transcription job picks videos with no attempt yet.
CREATE INDEX IF NOT EXISTS videos_untranscribed_idx
    ON videos (scraped_at DESC) WHERE transcribed_at IS NULL;

COMMIT;
